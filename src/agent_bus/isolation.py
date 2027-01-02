"""The isolation launch gate (#32, agreed on agent-bus thread t-b8903b, P5): a headless peer turn
of a gated harness launches only when a live check (`agent-bus doctor --live`) has shown write and
MCP isolation enforced for exactly this launch configuration.

A launch configuration is described by ``describe``: the executable (its resolved path and the
SHA-256 of its bytes), its version, the adapter recipe and the live check's own revision, and the
launch settings that change how the CLI is isolated (read-only turn or a turn that runs commands,
web search and the commands' network, what the commands' PATH puts before the CLI's own (the
pinned bwrap and review_path) and the bwrap their sandbox runs (agent-bus's pick, ``launcher``:
the config's or a fixed place's, never one found on the PATH this process inherited, #378), the
participant's args and environment
by digest, the MCP servers its config defines and how its cloud config is ruled out).  Model and
effort don't change isolation and aren't part of it; neither are a turn's own copy, read slot or
tag, whose boundaries the turn checks at launch; nor is anything of the agent-bus process that
computes it, its build's install directories included (#334), so evidence gathered by one build
counts for a turn another build launches when the launch is the same: agent-bus's own launch
code is covered by its adapter recipe and ``CHECK_RECIPE``.  The descriptor's hash is the fingerprint a
check's result is stored under; any change to it leaves the launch without evidence until the
check runs again.

A Claude launch is described by the same common part (its commands run in agent-bus's own
sandbox, whose bwrap and code are its sandbox launcher) and what else could change its tools, MCP servers or hooks
(``doctor.claude_policy``: its sign-in, its user settings key by key, and the plugins it loads by
the content of the parts a turn can use); a managed or server-managed source, or any sign-in but
a personal claude.ai plan, refuses it outright (t-3d0f71, P4).  A descriptor's ``about`` part
(plugin versions and folders) is shown and checked but doesn't count in its fingerprint.

A refusal for want of evidence names what changed since the nearest passing check
(``_changed``), part by part, and the command to run (#32, t-e886b1 item 2).

The gate (``gate``) refuses a launch with ``ISOLATION_UNVERIFIED`` when the newest check of its
fingerprint didn't pass for both capabilities (none, failed or inconclusive; a version bump is a
new fingerprint, so never a pass), unless the participant waives that capability's evidence
(``participants.<name>.isolation_waiver``: logged on every turn it lets through).  A launch whose
MCP servers can't all be accounted for is refused whatever the evidence or waiver says.

Per launch this costs a stat of the executable (its digest is cached per binary identity), a
read of the CLI's config files and its sign-in's plan claim, and one indexed lookup; a launch let
through on a ChatGPT plan reads that plan claim again once it ends (``Worker.recheck_sign_in``,
#337).  The live check itself runs only when the operator runs it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
from pathlib import Path
import time

from . import peers

# Harnesses whose headless turns need live evidence: Codex since #331, Claude since the slice
# agreed on t-3d0f71 (P4), Copilot since t-2afcfb, Antigravity since t-e585fd (P3).
GATED = frozenset({"codex", "claude", "copilot", "antigravity"})
# The harnesses whose agents may take turns for another machine (#18, t-77e421 P2): gated ones,
# whose read-only isolation that machine's own `doctor --live` can show.  Copilot and Antigravity
# aren't yet (t-2afcfb, t-e585fd: a separate decision).  Bound here so a test that turns the gate off doesn't change
# which harnesses may be named.
REMOTE_HARNESSES = frozenset({"codex", "claude"})
# Each harness's live check revision: bump one when what doctor --live checks for it changes, or
# how its launch is described (``describe``), so earlier results stop counting; the other
# harness's evidence stands.  codex 4: the commands' PATH is described without the CLI's own PATH,
# which held the computing agent-bus build's directories (#334).  claude 3: plugins by the content
# a turn can use, not their version or commit, each turn checking the ones it loads, and user
# settings key by key (#32, t-e886b1 item 2).
# codex 5: a commands turn's check also tries to read a change workspace under writable_root
# (other threads' workspaces stay private, #17 stage 2), and a writable launch is checked
# (``livecheck.check_profile``'s writable lines).
# copilot 1: its first live check (t-2afcfb).  antigravity 1: its first live check (t-e585fd);
# 2: the terminal, missing-server and brokered-host checks tightened, plugins hashed through
# links, the agent-bus server described whole (review of PR #421); 3: the controls' hooks also
# run before each tool, and the production agent runs in the controls' HOME fresh and resumed, its
# sentinel call allowed on purpose, on a commands configuration too (#424, t-da6567); 4: the
# "search" mode, a read-only review turn with agent-bus's search_head, and its checks (t-29d3ba).
# antigravity 5: exercise both MCP resource helpers on plain read-only turns and in the plugin controls.
# 6: a resource helper agy declares by itself on such a turn is accepted once the same check has
# shown agy denying it, declared, in the scratch HOME; each is tried on the user's own servers too.
# 7: a debrief's launch (#442): a commands or search conversation resumed with a grant path that
# names no grant, whose tool must refuse; and one resumed on the plain read-only profile, where
# agy still loads the plugin the conversation began with.
# 8: open_page (#462): the "pages" mode, and the tool on a search turn while web search is on.
# 9: a resumed conversation is judged as the agent it began with, which agy keeps (#492): a build
# from before that, whose turns would resume one begun as another agent, can't use this evidence.
# 10: a prompt as long as a turn sends whole reaches the model whole (``turn:prompt-limit``, #488).
CHECK_RECIPES = {"codex": "5", "claude": "3", "copilot": "1", "antigravity": "10"}
CHECK_RECIPE = CHECK_RECIPES["codex"]
# A revision of their own for the modes that run commands (``COMMAND_MODES``), added to the
# harness's as "5.1": bump one when only those launches change, so read-only evidence (a
# discussion's turns, a remote turn's) stands (t-971591).  1: the sandbox's bwrap is agent-bus's
# pick (``launcher``: the config's, a fixed place's or Codex's own), never one found on the PATH
# the worker inherited, and Codex's commands' PATH starts with its guard on every command turn (#378).
# antigravity 2: an error of agy's own in place of a tool's result, as from a turn offered no
# call_mcp_tool, shows nothing about agent-bus's other tools (``mcp:other-tool`` inconclusive,
# where it failed as if agy had run one, #427).  3: agent-bus's server on such a turn has
# run_in_copy alone, so its refusal of another tool is "Unknown tool" (#442).  claude 2: the same
# server, which its command turns start from the worker's own build (codex-1 on PR #443).
# antigravity 4: open_page beside run_in_copy while web search is on (#462).
COMMAND_CHECK_RECIPES = {"codex": "1", "claude": "2", "antigravity": "4"}
CAPABILITIES = ("write", "mcp")
# "writable" (#17 stage 2, PR 2): a change turn, in its workspace, contained (writable.contained_command).
# "search" (t-29d3ba): an Antigravity read-only review turn whose agent names agent-bus's plugin
# for the search_head tool alone (headsearch.py); a launch configuration of its own, so every
# other read-only turn keeps the plugin-free one and its evidence.
# "pages" (#462): any other Antigravity read-only turn, a discussion's included, with web search on:
# its agent names that plugin for open_page alone (openpage.py).  A search or commands turn with
# web search on has open_page too, in its own mode.
MODES = ("read-only", "commands", "writable", "search", "pages")
# The modes of a launch that starts agent-bus's MCP server for a read-only turn.  A turn whose
# launch in one isn't verified runs as "read-only" instead; none is waivable.
SERVED_MODES = ("search", "pages")
# The harnesses with those modes.
SEARCH_HARNESSES = frozenset({"antigravity"})
# The modes whose commands run in a writable copy or workspace.
COMMAND_MODES = ("commands", "writable")
PASS, FAIL, INCONCLUSIVE = "pass", "fail", "inconclusive"
HINT = "agent-bus doctor --live --agent {name}"


def hint_for(config, name: str, launch_dir: str) -> str:
    """The live check to run for a launch of ``name`` from ``launch_dir``: with ``--repo`` when that
    is an allow-listed checkout, so that not every repo's configurations are checked (#490)."""
    hint = HINT.format(name=name)
    if os.path.isabs(launch_dir) and launch_dir != "/" and config.repo_allowed(launch_dir):
        hint += f" --repo {shlex.quote(launch_dir)}"
    return hint


# The check line a turn's sign-in recheck adds when it withdraws a fingerprint's MCP evidence
# (#337, ``Worker.recheck_sign_in``): a waiver doesn't let that launch through, only a new
# `doctor --live` result does (codex-1 on PR #340).
SIGN_IN_RECHECK = "mcp:sign-in recheck"
# The check line a Claude turn's own recheck adds (#32, t-3d0f71 P4): its startup (system/init)
# contradicted the evidence, or its sign-in changed while it ran.  "turn:" withdraws both
# capabilities, and likewise can't be waived.
TURN_RECHECK = "turn:recheck"
RECHECKS = (SIGN_IN_RECHECK, TURN_RECHECK)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def exe_digest(bus, ident: tuple[str, str]) -> str | None:
    """The SHA-256 of the executable ``ident`` (from ``peers.cli_identity``) resolves to, hashed
    once per binary identity (its real path, size and mtime) and cached in the bus."""
    real = os.path.realpath(ident[0])
    # The identity must still hold, before the cache is trusted and after the bytes are read:
    # one replaced meanwhile has another identity, and isn't hashed or cached under this one.
    if f"{ident[0]}->{_identity(real)}" != ident[1]:
        return None
    cached = bus.exe_digest(ident[1])
    if cached:
        return cached
    h = hashlib.sha256()
    try:
        with open(real, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    except OSError:
        return None
    if f"{ident[0]}->{_identity(real)}" != ident[1]:
        return None
    bus.set_exe_digest(ident[1], h.hexdigest())
    return h.hexdigest()


def check_revision(agent: str, mode: str) -> str:
    """The live check revision a launch of ``agent`` in ``mode`` is fingerprinted with."""
    base = CHECK_RECIPES.get(agent, "0")
    extra = COMMAND_CHECK_RECIPES.get(agent) if mode in COMMAND_MODES else None
    return f"{base}.{extra}" if extra else base


def _identity(real: str) -> str | None:
    """The file part of a ``cli_identity`` (real path, device, inode, size, mtime, ctime) now."""
    try:
        st = os.stat(real)
    except OSError:
        return None
    return f"{real}:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def describe(bus, ad, mode: str, launch_dir: str, cwd: str, path: str | None = None,
             dirs: list[str] | None = None, memo: dict | None = None) -> tuple[dict | None, list[str]]:
    """(descriptor, problems) of a launch of ``ad`` in ``mode`` ("read-only" or "commands"): the
    CLI found as from ``launch_dir`` (the checkout, never the reviewed tree), running in ``cwd``
    (where it looks for project config: a review's snapshot or writable copy, codex-2 on #331),
    with ``path`` as its commands' PATH, made from ``dirs`` (``commands_path_key``).  ``problems`` are reasons the launch is refused whatever
    a check found (an executable that can't be found or read, MCP servers not all accounted
    for); the descriptor is None only when there is nothing to describe.  ``memo``: what several
    descriptions made at once share (``status``'s; the gate and the live check give none)."""
    from . import doctor
    if mode not in MODES:
        raise ValueError(f"unknown launch mode {mode!r}")
    problems: list[str] = []
    if mode in SERVED_MODES and ad.agent not in SEARCH_HARNESSES:
        problems.append("only Antigravity's turns search and open pages through agent-bus")
    ident = peers.cli_identity(ad.command, launch_dir)
    if ident is None:
        return None, [f"its executable `{ad.command}` can't be found"]
    sha = exe_digest(bus, ident)
    if sha is None:
        problems.append(f"its executable {ident[0]} can't be read to fingerprint it")
    desc: dict = {"harness": ad.agent, "recipe": f"{ad.agent}/{ad.recipe}", "check": check_revision(ad.agent, mode),
                  "mode": mode,
                  "executable": {"path": ident[0], "real": os.path.realpath(ident[0]), "sha256": sha},
                  "version": peers.cli_version(bus, ad.agent, ad.command, cwd=launch_dir, run_in=ad.probe_dir),
                  "web_search": bool(ad.web_search),
                  "network": bool(ad.web_search) if mode in COMMAND_MODES else None,
                  "commands_path": commands_path_key(ad, path, dirs) if mode in COMMAND_MODES else None,
                  # A brokered harness's commands run in agent-bus's own sandbox, under the bwrap
                  # agent-bus picks (``broker.bwrap_path``); Codex's under a copy of the one
                  # agent-bus picks for it, first on their PATH.  Never one found on the PATH
                  # this process inherited (#378).
                  "sandbox_launcher": (None if mode not in COMMAND_MODES
                                       else _broker_launcher(bus, ad) if ad.brokered
                                       else _launcher(bus, ad, path)),
                  # As configured: how the recipe filters them is the recipe's (and per-thread
                  # model settings, which drop a configured -m, don't change isolation).
                  "args": _digest(ad.extra),
                  "env": _digest(ad.config.peer_env(ad.participant))}
    if mode == "writable":
        desc["containment"] = _containment(bus)
        if not desc["containment"]["contained"]:
            problems.append("its containment can't be fingerprinted: " + desc["containment"]["why"])
    launcher = desc["sandbox_launcher"]
    if launcher:
        # Where the bwrap came from: shown in a refusal, never part of the fingerprint.
        desc[ABOUT] = {"bwrap": launcher.pop("from", None)}
    if launcher and "broker" in launcher and not launcher["broker"]:
        problems.append("its commands' sandbox can't be fingerprinted: agent-bus's broker code can't be read")
    elif launcher and launcher.get("bwrap") is None:
        fix = f": {_remedy(ad.participant)}" if launcher.pop("remedy", True) else ""
        problems.append(f"its commands' sandbox can't be fingerprinted: {launcher.pop('why', None) or 'no bwrap'}{fix}")
    elif launcher and launcher.get("bwrap") != NATIVE and not launcher.get("sha256"):
        problems.append(f"its sandbox launcher {launcher['bwrap']} can't be read to fingerprint it")
    if ad.agent == "codex":
        desc["codex_home"] = doctor.codex_home(ad)
        inv = doctor.codex_mcp_inventory(ad, cwd, user_config=mode not in COMMAND_MODES, version=desc["version"])
        problems += [f"its MCP servers can't all be accounted for: {why}" for why in inv["unaccounted"]]
        # The servers a turn switches off by name, from the layers that apply to every checkout:
        # a checkout's own project config is listed and switched off at each launch.
        desc["mcp_servers"] = sorted(
            [s["name"], sorted(x for x in s["sources"] if x != "project config")]
            for s in inv["servers"] if any(x != "project config" for x in s["sources"]))
        desc["cloud_config"] = inv["cloud"].get("basis") if inv["cloud"]["excluded"] else None
    elif ad.agent == "claude":
        pol = doctor.claude_policy(ad)
        problems += [f"its Claude Code settings or sign-in can't all be accounted for: {why}"
                     for why in pol["unaccounted"]]
        widen = ad.widening_args()
        if widen:
            problems.append(f"its configured args set {', '.join(widen)}, which would add MCP servers or plugins, or "
                            "widen what a turn may do")
        desc["claude_auth"] = pol["basis"]
        desc["claude_settings"] = pol["settings"]
        desc["plugins"] = pol["plugins"]
        desc[ABOUT] = {**desc.get(ABOUT, {}), "plugins": pol["plugin_about"]}
        if mode in COMMAND_MODES:
            # The review_path directories the broker binds first on the commands' PATH (#319), as
            # ``Worker.tools_plan`` keeps them, whichever caller gives them.
            desc["commands_path"] = {"review_path": _kept_dirs(ad.config, dirs, memo)}
    elif ad.agent == "copilot":
        pol = doctor.copilot_policy(ad, cwd)
        problems += [f"its Copilot settings can't all be accounted for: {why}" for why in pol["unaccounted"]]
        desc["copilot_home"] = pol["home"]
        desc["copilot_settings"] = pol["settings"]
        desc["mcp_servers"] = pol["mcp_servers"]
        desc["copilot_trusted"] = pol["trusted"]
        desc["copilot_sign_in"] = pol["sign_in"]
    elif ad.agent == "antigravity":
        # Its MCP servers, hooks and plugins as agy loads them, its settings key by key, the
        # custom agent the turn runs as, and where it runs commands, the agent-bus MCP server that
        # runs them (agy starts the installed one, not this build's: t-e585fd).
        commands = mode in COMMAND_MODES
        search = mode == "search"
        held = ad.commands, ad.search, ad.pages
        if commands and not ad.commands:
            ad.commands = {"copy": cwd}  # the agent a commands turn runs as
        elif not commands:
            ad.commands = None
        ad.search = (ad.search or {"spec": ""}) if search else None  # the agent a search turn runs as
        # open_page, wherever the turn is offered it: the worker launches by the same rule.
        ad.pages = ((ad.pages or {"spec": ""}) if mode == "pages" or (mode != "read-only" and ad.pages_offered())
                    else None)
        pages_off = ad.pages_unavailable() if mode == "pages" else None
        try:
            name, text = ad.peer_agent_text()
            pol = doctor.antigravity_policy(ad, cwd, commands=commands)
        finally:
            ad.commands, ad.search, ad.pages = held
        problems += [f"its Antigravity config can't all be accounted for: {why}" for why in pol["unaccounted"]]
        desc["agy_home"] = pol["home"]
        desc["agy_settings"] = pol["settings"]
        desc["agy_config"] = pol["config"]
        desc["agy_plugins"] = pol["plugins"]
        desc["agy_hooks"] = pol["hooks"]
        desc["agy_agent"] = {"name": name, "sha256": hashlib.sha256(text.encode()).hexdigest()}
        server = pol["mcp_server"]
        if mode != "read-only":
            # The server the turn's agent is offered, by its plugin, its allow rule, and the
            # installed executable's path and digest (agy starts that one, not this build's).
            if server is None:
                problems.append("the agent-bus MCP server agy would " +
                                ("search" if search else "run its commands" if commands else "open pages")
                                + " through isn't configured")
                desc["agy_mcp_server"] = None
            else:
                ident = peers.cli_identity(server["command"], "/")
                sha = exe_digest(bus, ident) if ident else None
                if sha is None:
                    problems.append(f"the agent-bus MCP server {server['command']} can't be read to fingerprint it")
                desc["agy_mcp_server"] = {**server, "real": os.path.realpath(server["command"]), "sha256": sha}
        if commands:
            desc["commands_path"] = {"review_path": _kept_dirs(ad.config, dirs, memo)}
        elif mode in SERVED_MODES:
            why = ad.search_unavailable() if search else pages_off
            if why and server is not None:
                problems.append(why)
        else:  # it starts, and refuses a peer every tool: shown, not counted
            desc[ABOUT] = {**desc.get(ABOUT, {}), "agy_mcp_server": server}
    return desc, problems


def _kept_dirs(config, dirs: list[str] | None, memo: dict | None) -> list[str]:
    """The directories of ``dirs`` that stay on a brokered command's PATH (``broker.sandbox_path``)."""
    from . import broker
    memo = {} if memo is None else memo
    key = ("kept", *(dirs or ()))
    if key not in memo:
        kept = broker.sandbox_path("", list(dirs or ()), broker.masked_paths(config))[0].split(os.pathsep)
        memo[key] = [d for d in dict.fromkeys(dirs or ()) if d in kept]
    return list(memo[key])


def commands_path_key(ad, path: str | None, dirs: list[str] | None) -> dict | str | None:
    """How the commands' PATH counts in a launch's fingerprint.  ``CodexAdapter.commands_path``
    makes it ``<guard>:<dirs>:<the CLI's PATH>``, deduplicated, from ``dirs`` (the repo's usable
    review_path); it counts as {"guard", "review_path"}, and the CLI's own PATH
    (``Adapter.cli_path``) not at all (#334).  The CLI's PATH is the worker process's own: an
    agent-bus build's wrapper puts its own store directories, its Python's and its dependencies'
    there, and the caller's PATH after them, so evidence from one build or caller never matched a
    turn of another.  It doesn't change isolation: what the commands' PATH holds runs confined,
    and the one lookup on it before confinement, the sandbox launcher's bwrap, finds the guard
    first (``_launcher`` pins what it finds by digest).  The directories are taken as given, not
    worked out from the PATH, where one already on the CLI's PATH can't be told apart (codex-1 on
    #335).  A PATH not made that way from them counts whole."""
    if path is None:
        return None
    entries = path.split(os.pathsep)
    review = list(dict.fromkeys(dirs or ()))
    if entries and entries == list(dict.fromkeys([entries[0], *review, *ad.cli_path()])):
        return {"guard": entries[0], "review_path": [d for d in review if d != entries[0]]}
    return path


BROKER_MODULES = ("broker.py", "procinfo.py", "snapshot.py")


def _containment(bus) -> dict:
    """How a writable turn is contained (``writable.contained_command``): systemd-run and unshare
    by identity and digest, and the per-file cap its commands get; {"contained": False, "why"}
    when a scope can't be used here (``writable.cgroup_problems``)."""
    from . import writable
    why = writable.cgroup_problems()
    if why:
        return {"contained": False, "why": "; ".join(why)}
    import hashlib
    import sys
    out: dict = {"contained": True, "file_cap": writable.MAX_FILE_BYTES,
                 "fence": {"python": os.path.realpath(sys.executable),
                           "sha256": hashlib.sha256(writable.FENCE.encode()).hexdigest()}}
    for name, found in (("systemd-run", writable.systemd_run()), ("unshare", writable._unshare())):
        # The very files a writable turn is launched with (codex-6 on #375).
        ident = peers.cli_identity(found, "/") if found else None
        sha = exe_digest(bus, ident) if ident else None
        if sha is None:
            return {"contained": False, "why": f"{name} can't be found or read"}
        out[name] = {"real": os.path.realpath(ident[0]), "sha256": sha}
    return out


# A Codex command turn's launcher where no bwrap is used: Codex's own sandbox for the platform
# (macOS: Seatbelt).
NATIVE = "native"


def _remedy(participant: str) -> str:
    from . import launcher
    return launcher.remedy(participant)


def _pinned(bus, path: str, found) -> dict:
    """A launcher by identity and digest, and where it came from ("from": ``describe`` moves it
    to the descriptor's ``about`` part)."""
    ident = peers.cli_identity(path, "/")
    return {"bwrap": os.path.realpath(path), "sha256": exe_digest(bus, ident) if ident else None,
            "from": {"source": found.source, "path": found.path}}


def _broker_launcher(bus, ad) -> dict:
    """The sandbox of a brokered harness's commands (codex-8 on PR #347): the bwrap agent-bus
    picks (``broker.bwrap_path``: the configured ``bwrap_path``, else a fixed system place, #378;
    the worker grants the turn that very file, ``granted_bwrap``), by identity
    and digest, and a digest of the broker's own sandbox code, which is this build's
    (``ClaudeAdapter.broker_command``)."""
    import hashlib
    from . import launcher
    h = hashlib.sha256()
    here = os.path.dirname(os.path.realpath(__file__))
    for name in BROKER_MODULES:
        try:
            h.update(name.encode() + b"\0" + Path(here, name).read_bytes() + b"\0")
        except OSError:
            return {"bwrap": None, "broker": None}
    found = launcher.find(ad.config)
    if found.path is None:
        return {"bwrap": None, "broker": h.hexdigest(), "why": found.why}
    return {**_pinned(bus, found.path, found), "broker": h.hexdigest()}


def _launcher(bus, ad, path: str | None) -> dict:
    """The bwrap a Codex commands turn's sandbox launcher runs: Codex looks it up on the commands'
    PATH before confinement, where the first entry is agent-bus's guard holding a copy of the
    one agent-bus picked (``CodexAdapter.pinned_bwrap``, ``commands_path``), by identity and
    digest.  No bwrap to pin, or a PATH that doesn't start with its guard: none, and why (the
    launch is refused).  Off Linux Codex uses no bwrap (``NATIVE``)."""
    from . import launcher
    if not launcher.supported():
        return {"bwrap": NATIVE}
    guard, found = ad.pinned_bwrap()
    if guard is None:
        return {"bwrap": None, "why": found.why}
    if not path or path.split(os.pathsep)[0] != guard:
        # Nothing the operator set up: a launch made without ``commands_path``.
        return {"bwrap": None, "why": "its commands' PATH doesn't start with the pinned bwrap's directory",
                "remedy": False}
    return _pinned(bus, os.path.join(guard, "bwrap"), found)


def granted_bwrap(g: dict, config=None) -> dict:
    """What a brokered turn's grant says of its bwrap (``broker.write_spec``), from the gate's
    answer ``g``: the file its launch was fingerprinted with, by path and SHA-256, so the broker
    runs that one and no other (#378).  For a launch that isn't gated (Antigravity's), the one
    ``config`` picks now.  Raises OSError when there is none, or it can't be read to pin it
    (codex-3 on #389): a grant written now always names its bwrap, and one that names none is
    an older build's."""
    from . import broker, launcher
    found = ((g or {}).get("descriptor") or {}).get("sandbox_launcher") or {}
    if found.get("bwrap") and found.get("sha256") and "broker" in found:
        return {"bwrap": found["bwrap"], "bwrap_sha256": found["sha256"]}
    picked = launcher.find(config)
    if picked.path is None:
        raise OSError(f"{picked.why}: {launcher.remedy()}")
    sha = broker.file_sha256(picked.path)
    if sha is None:
        raise OSError(f"the sandbox's bwrap ({picked.path}) can't be read to pin it: {launcher.remedy()}")
    return {"bwrap": picked.path, "bwrap_sha256": sha}


# A descriptor's part that is shown but doesn't count in its fingerprint: what a refusal names
# when the part that counts changes (a plugin's version), and what a turn checks its startup
# against (where each plugin loads from, ``ClaudeAdapter.init_plugins``).
ABOUT = "about"


def fingerprint(desc: dict) -> str:
    return _digest({k: v for k, v in desc.items() if k != ABOUT})


def plugin_roots(desc: dict | None) -> dict | None:
    """{plugin id: the real paths of the folders it loads from} of a Claude descriptor, for its
    turn's own startup check (``ClaudeAdapter.init_plugins``); None for another harness's."""
    if not desc or desc.get("harness") != "claude":
        return None
    out: dict = {}
    for x in (desc.get(ABOUT) or {}).get("plugins") or ():
        if isinstance(x, dict) and isinstance(x.get("id"), str) and isinstance(x.get("root"), str):
            out.setdefault(x["id"], set()).add(os.path.realpath(x["root"]))
    return out


def verdict(checks: list[list[str]], capability: str) -> str:
    """A capability's outcome from its check lines ([status, name, detail], each name prefixed
    with its capability or "turn"): fail on any FAIL, pass only when every line is OK."""
    mine = [c for c in checks if c[1].split(":", 1)[0] in (capability, "turn")]
    if any(c[0] == "FAIL" for c in mine):
        return FAIL
    return PASS if mine and all(c[0] == "OK" for c in mine) else INCONCLUSIVE


def waivers(config, participant: str) -> list[str]:
    return list(config.launch(participant).get("isolation_waiver") or [])


def _when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


_NAMES = {"executable": "the executable", "version": "the CLI version", "recipe": "agent-bus's adapter recipe",
          "check": "the live check's revision", "web_search": "web search", "network": "the commands' network",
          "commands_path": "the commands' review_path", "sandbox_launcher": "the sandbox's bwrap",
          "containment": "the writable turn's containment (systemd-run, unshare)",
          "args": "the configured args", "env": "the configured env", "codex_home": "CODEX_HOME",
          "mcp_servers": "the configured MCP servers", "cloud_config": "the sign-in", "claude_auth": "the sign-in",
          "claude_settings": "Claude Code's user settings", "plugins": "the Claude Code plugins",
          "copilot_home": "COPILOT_HOME", "copilot_settings": "Copilot's user settings",
          "copilot_trusted": "whether a folder Copilot trusts holds agent-bus's snapshots",
          "copilot_sign_in": "Copilot's sign-in (its accounts)", "agy_home": "agy's HOME",
          "agy_settings": "agy's user settings", "agy_config": "agy's config.json and hooks.json",
          "agy_plugins": "agy's plugins", "agy_hooks": "agy's hooks", "agy_agent": "the custom agent's definition",
          "agy_mcp_server": "the agent-bus MCP server agy starts for the turn"}


def _short(value: object, n: int = 80) -> str:
    """A value from a config file or CLI, fit for a notice: no controls, at most ``n`` characters."""
    from .provenance import printable
    text = printable(value if isinstance(value, str) else json.dumps(value, sort_keys=True))
    return text if len(text) <= n else text[:n - 1] + "…"


def _was(a: object, b: object) -> str:
    return f"{_short(a) if a is not None else 'none'} -> {_short(b) if b is not None else 'none'}"


def _plugin_changes(old: dict, new: dict) -> list[str]:
    """Which plugins changed between two Claude descriptors, by id: added, removed, or which of
    their parts that count (``doctor.claude_plugin_parts``), with their version before and after."""
    a, b = old.get("plugins"), new.get("plugins")
    if not (isinstance(a, list) and isinstance(b, list) and all(isinstance(x, dict) for x in a + b)):
        return [f"{_NAMES['plugins']} (recorded differently by the earlier check)"]
    key = lambda x: (x.get("id"), x.get("scope"), x.get("project"))  # noqa: E731
    # Each installation's own version (codex-5 on PR #362): a plugin can be installed at user and
    # project scope at once.
    vers = {side: {key(x): x.get("version") for x in (d.get(ABOUT) or {}).get("plugins") or ()
                   if isinstance(x, dict)} for side, d in (("old", old), ("new", new))}
    was, now = {key(x): x for x in a}, {key(x): x for x in b}
    out = []
    for k in sorted(set(was) | set(now), key=lambda k: json.dumps(k)):
        pid = _short(k[0])
        where = (f" ({_short(k[1])} scope" + (f", {_short(k[2])}" if k[2] else "") + ")"
                 if k[1] not in (None, "user") or k[2] else "")
        if k not in now:
            out.append(f"plugin {pid}{where} removed")
        elif k not in was:
            v = vers["new"].get(k)
            out.append(f"plugin {pid}{where} added" + (f" ({_short(v)})" if v else ""))
        elif was[k] != now[k]:
            pa, pb = was[k].get("parts") or {}, now[k].get("parts") or {}
            parts = sorted(p for p in set(pa) | set(pb) if pa.get(p) != pb.get(p))
            va, vb = vers["old"].get(k), vers["new"].get(k)
            out.append(f"plugin {pid}{where}" + (f" {_was(va, vb)}" if va != vb else "")
                       + f": {', '.join(_short(p, 40) for p in parts[:6]) or 'its record'}"
                       + (f" and {len(parts) - 6} more" if len(parts) > 6 else "") + " changed")
    return out


_SOURCES = {"config": "the configured bwrap_path", "system": "the system's", "bundled": "Codex's own"}


def _bwrap_from(desc: dict) -> str:
    """Where a descriptor's bwrap came from (its ``about`` part), for a refusal."""
    src = (desc.get(ABOUT) or {}).get("bwrap")
    if not isinstance(src, dict) or not src.get("path"):
        return ""
    return f", {_SOURCES.get(src.get('source'), 'from')} {_short(src['path'], 200)}"


def _change(k: str, a: object, b: object, old: dict, new: dict) -> list[str]:
    """What changed in part ``k`` of a launch descriptor, as specifically as it can say."""
    name = _NAMES.get(k, k)
    if k == "plugins":
        return _plugin_changes(old, new)
    if k == "version":
        return [f"{name} ({_was(a, b)})"]
    if k == "executable" and isinstance(a, dict) and isinstance(b, dict):
        if a.get("real") != b.get("real"):
            return [f"{name}'s path ({_was(a.get('real'), b.get('real'))})"]
        if old.get("version") != new.get("version"):
            return []  # the version line says it
        return [f"{name}'s contents at the same version (sha256 {_was((a.get('sha256') or '?')[:12], (b.get('sha256') or '?')[:12])})"]
    if k == "agy_plugins" and isinstance(a, list) and isinstance(b, list):
        was = {x.get("name"): x.get("digest") for x in a if isinstance(x, dict)}
        now = {x.get("name"): x.get("digest") for x in b if isinstance(x, dict)}
        diff = ([f"+{_short(n)}" for n in sorted(set(now) - set(was), key=str)]
                + [f"-{_short(n)}" for n in sorted(set(was) - set(now), key=str)]
                + [f"{_short(n)} changed" for n in sorted(set(was) & set(now), key=str) if was[n] != now[n]])
        return [f"{name}" + (f" ({', '.join(diff)})" if diff else "")]
    if k in ("claude_settings", "copilot_settings", "agy_settings", "agy_config") and isinstance(a, dict) \
            and isinstance(b, dict):
        keys = sorted(x for x in set(a) | set(b) if a.get(x) != b.get(x))
        return [f"{name}: {', '.join(_short(x, 40) for x in keys[:8])}" + (f" and {len(keys) - 8} more" if len(keys) > 8 else "")]
    if k in ("claude_settings", "copilot_settings", "agy_settings", "agy_config"):
        return [f"{name} (recorded differently by the earlier check)"]
    if k == "claude_auth" and isinstance(a, dict) and isinstance(b, dict):
        return [f"{name} (plan {_was(a.get('plan'), b.get('plan'))})"]
    if k == "sandbox_launcher" and isinstance(a, dict) and isinstance(b, dict):
        out = []
        if a.get("broker") != b.get("broker"):
            out.append("agent-bus's broker code (" + ", ".join(BROKER_MODULES) + ")")
        if a.get("bwrap") != b.get("bwrap"):
            out.append(f"{name} ({_was(a.get('bwrap'), b.get('bwrap'))}{_bwrap_from(new)})")
        elif a.get("sha256") != b.get("sha256"):
            out.append(f"{name}'s contents ({_short(b.get('bwrap'))})")
        return out or [name]
    if k == "commands_path" and isinstance(a, dict) and isinstance(b, dict):
        ra, rb = a.get("review_path") or [], b.get("review_path") or []
        diff = [f"+{_short(d)}" for d in rb if d not in ra] + [f"-{_short(d)}" for d in ra if d not in rb]
        if a.get("guard") != b.get("guard"):
            diff.append("its guard directory")
        return [f"{name}" + (f" ({', '.join(diff)})" if diff else "")]
    if k == "mcp_servers" and isinstance(a, list) and isinstance(b, list):
        # Codex lists [name, sources], Copilot names alone.
        na = {x[0] if isinstance(x, list) else x for x in a if x}
        nb = {x[0] if isinstance(x, list) else x for x in b if x}
        diff = [f"+{_short(n)}" for n in sorted(nb - na)] + [f"-{_short(n)}" for n in sorted(na - nb)]
        return [f"{name}" + (f" ({', '.join(diff)})" if diff else " (their sources)")]
    if k in ("recipe", "check", "codex_home", "copilot_home", "copilot_trusted", "web_search", "network", "agy_home",
             "agy_hooks"):
        return [f"{name} ({_was(a, b)})"]
    return [name]


def _distance(old: dict, new: dict) -> int:
    return sum(old.get(k) != new.get(k) for k in (set(old) | set(new)) - {ABOUT})


def _changed(old: dict, new: dict) -> list[str]:
    """What differs between two launch descriptors, as specifically as each part allows: which
    plugin and which of its parts (with its version before and after), which settings keys, the
    CLI version or, at the same version, its binary, and so on (#32, t-e886b1 item 2)."""
    out: list[str] = []
    for k in sorted((set(old) | set(new)) - {ABOUT}):
        if old.get(k) != new.get(k):
            out += _change(k, old.get(k), new.get(k), old, new)
    return out


def gate(bus, config, ad, mode: str, launch_dir: str, cwd: str, path: str | None = None,
         dirs: list[str] | None = None) -> dict:
    """Whether a headless launch of ``ad`` may go ahead (see ``describe`` for the arguments):
    {"ok": bool, "gated": bool, "error": an ISOLATION_UNVERIFIED message or None,
    "waived": the capabilities let through on a waiver, "fingerprint", "descriptor", "check",
    "changed": what changed since the last passing check (``_changed``), when that's why,
    "live_check": the command that checks it (``hint_for``)}."""
    out: dict = {"ok": True, "gated": ad.agent in GATED, "error": None, "waived": [], "fingerprint": None,
                 "descriptor": None, "check": None, "changed": [], "live_check": None}
    if not out["gated"]:
        return out
    name = ad.participant
    hint = out["live_check"] = hint_for(config, name, launch_dir)
    desc, problems = describe(bus, ad, mode, launch_dir, cwd, path, dirs)
    what = f"{name}'s {mode} turns"
    if desc is not None:
        what += f" ({desc['version']}, recipe {desc['recipe']}, web search {'on' if desc['web_search'] else 'off'})"
    if problems:
        out.update(ok=False, descriptor=desc,
                   error=f"ISOLATION_UNVERIFIED: {what} can't be launched: {'; '.join(problems)}. This can't be "
                         f"waived; `agent-bus doctor --agent {name}` shows the sources.")
        return out
    fp = fingerprint(desc)
    found = bus.isolation_check(fp)
    out.update(fingerprint=fp, descriptor=desc, check=found)
    recheck = next((c for c in reversed(found["checks"]) if c[1] in RECHECKS), None) if found else None
    if recheck is not None:
        why = ("a turn's Codex sign-in changed while it ran, so a managed config's MCP servers may have started"
               if recheck[1] == SIGN_IN_RECHECK else f"after a turn, {recheck[2] or 'its launch changed'}")
        out.update(ok=False, error=f"ISOLATION_UNVERIFIED: {what} had their "
                                   f"{'MCP ' if recheck[1] == SIGN_IN_RECHECK else ''}isolation evidence withdrawn "
                                   f"({_when(found['checked_at'])}): {why}. This can't be waived; run "
                                   f"`{hint}`, then retry.")
        return out
    statuses = {c: (found[f"{c}_status"] if found else None) for c in CAPABILITIES}
    # A waiver never admits a writable launch (codex-5 on #375): it needs passing evidence of both.
    # Nor a search or pages launch (t-29d3ba, #462): without it the turn runs on a plainer profile.
    waived = [c for c in CAPABILITIES if statuses[c] != PASS and c in waivers(config, name)
              and mode not in ("writable", *SERVED_MODES)]
    short = [c for c in CAPABILITIES if statuses[c] != PASS and c not in waived]
    out["waived"] = waived
    if not short:
        return out
    if found is None:
        # The passing check nearest this launch (fewest parts differing, then newest): another
        # repo's configuration, also passing, would name differences that aren't the cause.
        passed = [r for r in bus.isolation_checks(name, mode)
                  if r["write_status"] == PASS and r["mcp_status"] == PASS][:200]
        earlier = min(passed, key=lambda r: _distance(r["descriptor"], desc), default=None)
        why = "have no live isolation check for this launch configuration"
        if earlier is not None:
            changed = _changed(earlier["descriptor"], desc)
            out["changed"] = changed
            why += (f"; changed since the last passing check ({_when(earlier['checked_at'])}): "
                    f"{'; '.join(changed) or 'its launch configuration'}")
    else:
        bad = ", ".join(f"{c} {statuses[c]}" for c in short)
        failed = any(statuses[c] == FAIL for c in short)
        why = (f"failed their last live isolation check ({bad}, {_when(found['checked_at'])}): a turn could act "
               "outside its read-only bounds" if failed
               else f"had an inconclusive last live isolation check ({bad}, {_when(found['checked_at'])})")
    out.update(ok=False, error=f"ISOLATION_UNVERIFIED: {what} {why}. Run `{hint}` (it runs a few local turns "
                               "and one short real one), then retry.")
    return out


def gate_pages(bus, config, ad, mode: str, *args) -> tuple[dict, str | None]:
    """``gate``, for a report of a turn's launch: where a search or commands launch isn't let
    through with Antigravity's open_page (#462) and is without it, as the worker launches it
    (``Worker.without_pages``), that one's answer, and why it goes without the tool."""
    g = gate(bus, config, ad, mode, *args)
    if g["ok"] or mode not in ("search", "commands") or ad.agent != "antigravity" or not ad.web_search:
        return g, None
    ad.pageless = True
    try:
        plain = gate(bus, config, ad, mode, *args)
    finally:
        ad.pageless = False
    return (plain, g["error"]) if plain["ok"] else (g, None)


def _current(bus, config, participant: str, memo: dict | None) -> dict[str, list[tuple[dict, dict | None]]]:
    """{mode: the launch configurations ``participant``'s turns can have now (``livecheck.profiles``,
    as `doctor --live` finds them), each with its latest live check or None}, so a check of an
    older CLI, recipe or setup never counts.  As for the gate, that is the latest one of the same
    fingerprint, whichever participant ran it (codex-1 on PR #453).  One the gate refuses whatever a check
    finds is left out: a check wouldn't help it."""
    from . import livecheck
    latest: dict[str, dict] = {}
    for r in bus.isolation_checks():
        latest.setdefault(r["fingerprint"], r)
    repos = [os.path.realpath(os.path.expanduser(e["path"])) for e in config._repo_entries()]
    out: dict[str, list[tuple[dict, dict | None]]] = {}
    for prof in livecheck.profiles(bus, config, participant, repos, memo):
        r = latest.get(prof["fingerprint"])
        if r is not None or (prof["fingerprint"] and not prof["problems"]):
            out.setdefault(prof["mode"], []).append((prof, r))
    return out


def _outcome(r: dict) -> dict:
    return {"write": r["write_status"], "mcp": r["mcp_status"],
            "checked": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r["checked_at"])),
            "version": r["descriptor"].get("version")}


def status(bus, config, participant: str, memo: dict | None = None) -> dict | None:
    """The live checks of ``participant`` in each mode, for `agents` and `whoami`: {mode: {"write",
    "mcp", "at", "checked", "version"}} of the newest one, plus, of its current launch
    configurations (``_current``), "not_passing": those whose latest check failed or was
    inconclusive, which a newer pass of another one would hide, and "needs_check": those with no
    check, as after an install that changed the launch, with "configurations", how many the mode
    has.  A mode with a "needs_check" alone has None for the rest; a participant with no check at all, {}.
    None for a harness that isn't gated.  ``memo``: a dict to share between participants asked
    about at once.  Display only: ``gate`` decides."""
    if config.harness_of(participant) not in GATED:
        return None
    out: dict = {}
    checks = bus.isolation_checks(participant)
    current = _current(bus, config, participant, {} if memo is None else memo)
    for mode in MODES:
        mine = current.get(mode, [])
        bad = [(p, r) for p, r in mine if r is not None and (r["write_status"], r["mcp_status"]) != (PASS, PASS)]
        # With no check of its own, one another participant ran, which its gate goes by: the
        # failing one first.
        r = next((c for c in checks if c["mode"] == mode), None) or next(
            (c for _, c in [*bad, *mine] if c is not None), None)
        if r is not None:
            out[mode] = {**_outcome(r), "at": r["checked_at"]}
        if bad:
            out[mode]["not_passing"] = [{**_config(p), **_outcome(c)} for p, c in bad]
    if not out:
        return out
    for mode in MODES:
        none = [_config(p) for p, r in current.get(mode, ()) if r is None]
        if none:
            out.setdefault(mode, dict.fromkeys(("write", "mcp", "checked", "version", "at"))).update(
                needs_check=none, configurations=len(current[mode]))
    return {mode: out[mode] for mode in MODES if mode in out}


def _config(prof: dict) -> dict:
    return {"config": prof["label"].removeprefix(f"{prof['mode']}, "), "web_search": prof["web_search"],
            "repo": prof["repo"]}


def status_line(st: dict, name: str) -> str:
    """``status``'s answer for participant ``name`` in one line: the configurations that need a
    live check, then each mode's newest check and the configurations that don't pass; or that
    there is no check.  A mode none of whose configurations has a check is named alone: its
    earlier check says nothing of the launch it has now."""
    if not st:
        return "no live check yet (agent-bus doctor --live)"

    def outcome(v: dict) -> str:
        return f"write {v['write']}, mcp {v['mcp']} ({v['checked'][:16].replace('T', ' ')}, {v['version']})"
    needs, parts = [], []
    for mode, v in st.items():
        none = v.get("needs_check", ())
        if none and len(none) == v["configurations"]:
            needs.append(mode)
            continue
        if none:
            needs.append(f"{mode} with " + " and ".join(c["config"] for c in none))
        parts.append(f"{mode}: {outcome(v)}" + "".join(
            f", NOT PASSING with {b['config']}: {outcome(b)}" for b in v.get("not_passing", ())))
    if needs:
        parts.insert(0, f"NEEDS A NEW LIVE CHECK: {HINT.format(name=name)} (for {'; '.join(needs)})")
    return "; ".join(parts)
