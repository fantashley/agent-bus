"""The isolation launch gate (#32, agreed on agent-bus thread t-b8903b, P5): a headless peer turn
of a gated harness launches only when a live check (`agent-bus doctor --live`) has shown write and
MCP isolation enforced for exactly this launch configuration.

A launch configuration is described by ``describe``: the executable (its resolved path and the
SHA-256 of its bytes), its version, the adapter recipe and the live check's own revision, and the
launch settings that change how the CLI is isolated (read-only turn or a turn that runs commands,
web search and the commands' network, what the commands' PATH puts before the CLI's own (the
pinned bwrap and review_path) and the bwrap it finds, the participant's args and environment
by digest, the MCP servers its config defines and how its cloud config is ruled out).  Model and
effort don't change isolation and aren't part of it; neither are a turn's own copy, read slot or
tag, whose boundaries the turn checks at launch; nor is anything of the agent-bus process that
computes it, its build's install directories included (#334), so evidence gathered by one build
counts for a turn another build launches when the launch is the same: agent-bus's own launch
code is covered by its adapter recipe and ``CHECK_RECIPE``.  The descriptor's hash is the fingerprint a
check's result is stored under; any change to it leaves the launch without evidence until the
check runs again.

A Claude launch is described by the same common part (no sandbox launcher: its commands run in
agent-bus's own sandbox) and what else could change its tools, MCP servers or hooks
(``doctor.claude_policy``: its sign-in, its user settings and enabled plugins); a managed or
server-managed source, or any sign-in but a personal claude.ai plan, refuses it outright
(t-3d0f71, P4).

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
from pathlib import Path
import time

from . import peers

# Harnesses whose headless turns need live evidence: Codex since #331, Claude since the slice
# agreed on t-3d0f71 (P4).  Antigravity and Copilot get their live checks, and the gate, in later
# slices of #32 (t-b8903b).
GATED = frozenset({"codex", "claude"})
# Each harness's live check revision: bump one when what doctor --live checks for it changes, or
# how its launch is described (``describe``), so earlier results stop counting; the other
# harness's evidence stands.  codex 4: the commands' PATH is described without the CLI's own PATH,
# which held the computing agent-bus build's directories (#334).  claude 1: the first.
CHECK_RECIPES = {"codex": "4", "claude": "2"}
CHECK_RECIPE = CHECK_RECIPES["codex"]
CAPABILITIES = ("write", "mcp")
MODES = ("read-only", "commands")
PASS, FAIL, INCONCLUSIVE = "pass", "fail", "inconclusive"
HINT = "agent-bus doctor --live --agent {name}"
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


def _identity(real: str) -> str | None:
    """The file part of a ``cli_identity`` (real path, device, inode, size, mtime, ctime) now."""
    try:
        st = os.stat(real)
    except OSError:
        return None
    return f"{real}:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def describe(bus, ad, mode: str, launch_dir: str, cwd: str, path: str | None = None,
             dirs: list[str] | None = None) -> tuple[dict | None, list[str]]:
    """(descriptor, problems) of a launch of ``ad`` in ``mode`` ("read-only" or "commands"): the
    CLI found as from ``launch_dir`` (the checkout, never the reviewed tree), running in ``cwd``
    (where it looks for project config: a review's snapshot or writable copy, codex-2 on #331),
    with ``path`` as its commands' PATH, made from ``dirs`` (``commands_path_key``).  ``problems`` are reasons the launch is refused whatever
    a check found (an executable that can't be found or read, MCP servers not all accounted
    for); the descriptor is None only when there is nothing to describe."""
    from . import doctor
    if mode not in MODES:
        raise ValueError(f"unknown launch mode {mode!r}")
    problems: list[str] = []
    ident = peers.cli_identity(ad.command, launch_dir)
    if ident is None:
        return None, [f"its executable `{ad.command}` can't be found"]
    sha = exe_digest(bus, ident)
    if sha is None:
        problems.append(f"its executable {ident[0]} can't be read to fingerprint it")
    desc: dict = {"harness": ad.agent, "recipe": f"{ad.agent}/{ad.recipe}", "check": CHECK_RECIPES.get(ad.agent, "0"),
                  "mode": mode,
                  "executable": {"path": ident[0], "real": os.path.realpath(ident[0]), "sha256": sha},
                  "version": peers.cli_version(bus, ad.agent, ad.command, cwd=launch_dir, run_in=ad.probe_dir),
                  "web_search": bool(ad.web_search),
                  "network": bool(ad.web_search) if mode == "commands" else None,
                  "commands_path": commands_path_key(ad, path, dirs) if mode == "commands" else None,
                  # A brokered harness's commands run in agent-bus's own sandbox, whose bwrap is
                  # agent-bus's (``broker.bwrap_path``), never one the CLI finds.
                  "sandbox_launcher": (None if mode != "commands"
                                       else _broker_launcher(bus, ad, launch_dir) if ad.brokered
                                       else _launcher(bus, ad, launch_dir, path)),
                  # As configured: how the recipe filters them is the recipe's (and per-thread
                  # model settings, which drop a configured -m, don't change isolation).
                  "args": _digest(ad.extra),
                  "env": _digest(ad.config.peer_env(ad.participant))}
    launcher = desc["sandbox_launcher"]
    if launcher and "broker" in launcher and not (launcher["broker"] and launcher["bwrap"]):
        problems.append("its commands' sandbox can't be fingerprinted: "
                        + ("agent-bus's broker code can't be read" if not launcher["broker"]
                           else launcher.get("why") or "no bwrap on the PATH the broker gets"))
    elif launcher and launcher.get("bwrap") != "bundled" and not launcher.get("sha256"):
        problems.append(f"its sandbox launcher {launcher['bwrap']} can't be read to fingerprint it")
    if ad.agent == "codex":
        desc["codex_home"] = doctor.codex_home(ad)
        inv = doctor.codex_mcp_inventory(ad, cwd, user_config=mode != "commands", version=desc["version"])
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
        if mode == "commands":
            # The review_path directories the broker binds first on the commands' PATH (#319), as
            # ``Worker.tools_plan`` keeps them, whichever caller gives them.
            from . import broker
            kept = broker.sandbox_path("", list(dirs or ()), broker.masked_paths(ad.config))[0].split(os.pathsep)
            desc["commands_path"] = {"review_path": [d for d in dict.fromkeys(dirs or ()) if d in kept]}
    return desc, problems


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


def _broker_launcher(bus, ad, launch_dir: str) -> dict:
    """The sandbox of a brokered harness's commands (codex-8 on PR #347): the bwrap agent-bus's
    broker finds on the PATH the turn's MCP server inherits (``broker.bwrap_path``), by identity
    and digest, and a digest of the broker's own sandbox code, which is this build's
    (``ClaudeAdapter.broker_command``)."""
    import hashlib
    import shutil
    h = hashlib.sha256()
    here = os.path.dirname(os.path.realpath(__file__))
    for name in BROKER_MODULES:
        try:
            h.update(name.encode() + b"\0" + Path(here, name).read_bytes() + b"\0")
        except OSError:
            return {"bwrap": None, "broker": None}
    # The PATH the turn's CLI gets, and its MCP server with it: anchored to the turn's launch
    # directory as ``Adapter.anchored`` does it (codex-8 on PR #347).  Unanchored, a relative entry
    # would be searched from the server's own directory, the reviewed copy: refused.
    raw = {**os.environ, **ad.child_env()}.get("PATH")
    if raw is None:
        search = os.defpath
    elif ad.launch_dir:
        search = os.pathsep.join(peers.path_dirs(raw, ad.launch_dir))
    elif all(os.path.isabs(e) for e in raw.split(os.pathsep)):
        search = raw
    else:
        return {"bwrap": None, "broker": h.hexdigest(),
                "why": "its PATH has relative entries, which the broker would search from the reviewed copy"}
    found = shutil.which("bwrap", path=search)
    ident = peers.cli_identity(found, launch_dir) if found else None
    if ident is None:
        return {"bwrap": None, "broker": h.hexdigest()}
    return {"bwrap": os.path.realpath(ident[0]), "sha256": exe_digest(bus, ident), "broker": h.hexdigest()}


def _launcher(bus, ad, launch_dir: str, path: str | None) -> dict:
    """The bwrap a commands turn's sandbox launcher finds (codex looks it up on the commands'
    PATH, else the CLI's own, before confinement: ``CodexAdapter.commands_path``), by identity
    and digest; "bundled" when there's none, and codex uses its own (codex-7 on #331)."""
    import shutil
    search = path or {**os.environ, **ad.child_env()}.get("PATH") or os.defpath
    search = os.pathsep.join(e if os.path.isabs(e) else os.path.join(launch_dir, e or ".")
                             for e in search.split(os.pathsep))
    found = shutil.which("bwrap", path=search)
    ident = peers.cli_identity(found, launch_dir) if found else None
    if ident is None:
        return {"bwrap": "bundled"}
    return {"bwrap": os.path.realpath(ident[0]), "sha256": exe_digest(bus, ident)}


def fingerprint(desc: dict) -> str:
    return _digest(desc)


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


def _changed(old: dict, new: dict) -> list[str]:
    """Which parts of a launch configuration differ, by name."""
    names = {"executable": "the executable", "version": "the CLI version", "recipe": "agent-bus's adapter recipe",
             "check": "the live check", "web_search": "web search", "network": "the commands' network",
             "commands_path": "the commands' PATH (review_path)", "sandbox_launcher": "the sandbox's bwrap",
             "args": "the configured args",
             "env": "the configured env", "codex_home": "CODEX_HOME", "mcp_servers": "the configured MCP servers",
             "cloud_config": "the sign-in", "claude_auth": "the sign-in",
             "claude_settings": "Claude Code's user settings", "plugins": "the enabled Claude Code plugins"}
    return [names.get(k, k) for k in sorted(set(old) | set(new)) if old.get(k) != new.get(k)]


def gate(bus, config, ad, mode: str, launch_dir: str, cwd: str, path: str | None = None,
         dirs: list[str] | None = None) -> dict:
    """Whether a headless launch of ``ad`` may go ahead (see ``describe`` for the arguments):
    {"ok": bool, "gated": bool, "error": an ISOLATION_UNVERIFIED message or None,
    "waived": the capabilities let through on a waiver, "fingerprint", "descriptor", "check"}."""
    out: dict = {"ok": True, "gated": ad.agent in GATED, "error": None, "waived": [], "fingerprint": None,
                 "descriptor": None, "check": None}
    if not out["gated"]:
        return out
    name = ad.participant
    hint = HINT.format(name=name)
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
    waived = [c for c in CAPABILITIES if statuses[c] != PASS and c in waivers(config, name)]
    short = [c for c in CAPABILITIES if statuses[c] != PASS and c not in waived]
    out["waived"] = waived
    if not short:
        return out
    if found is None:
        earlier = next((r for r in bus.isolation_checks(name, mode)
                        if r["write_status"] == PASS and r["mcp_status"] == PASS), None)
        why = "have no live isolation check for this launch configuration"
        if earlier is not None:
            changed = _changed(earlier["descriptor"], desc)
            why += (f": {', '.join(changed) or 'it'} changed since the last passing check "
                    f"({_when(earlier['checked_at'])})")
    else:
        bad = ", ".join(f"{c} {statuses[c]}" for c in short)
        failed = any(statuses[c] == FAIL for c in short)
        why = (f"failed their last live isolation check ({bad}, {_when(found['checked_at'])}): a turn could act "
               "outside its read-only bounds" if failed
               else f"had an inconclusive last live isolation check ({bad}, {_when(found['checked_at'])})")
    out.update(ok=False, error=f"ISOLATION_UNVERIFIED: {what} {why}. Run `{hint}` (it runs a few local turns "
                               "and one short real one), then retry.")
    return out


def status(bus, config, participant: str) -> dict | None:
    """The newest live check of ``participant`` in each mode, for `agents` and `whoami`:
    {mode: {"write", "mcp", "at", "version"}}; None for a harness that isn't gated."""
    if config.harness_of(participant) not in GATED:
        return None
    out = {}
    for mode in MODES:
        rows = bus.isolation_checks(participant, mode)
        if rows:
            r = rows[0]
            out[mode] = {"write": r["write_status"], "mcp": r["mcp_status"], "at": r["checked_at"],
                         "checked": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r["checked_at"])),
                         "version": r["descriptor"].get("version")}
    return out


def status_line(st: dict) -> str:
    """``status``'s answer in one line: each mode's newest check, or that there is none."""
    if not st:
        return "no live check yet (agent-bus doctor --live)"
    return "; ".join(f"{mode}: write {v['write']}, mcp {v['mcp']} ({_when(v['at'])}, {v['version']})"
                     for mode, v in st.items())
