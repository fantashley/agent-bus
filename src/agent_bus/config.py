"""Paths and user configuration.

Configuration lives in ``$XDG_CONFIG_HOME/agent-bus/config.json`` (Home Manager
writes it); every key is optional.  ``AGENT_BUS_CONFIG`` and ``AGENT_BUS_DB``
override the locations, which the tests rely on.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

# The CLI harnesses agent-bus knows how to drive, as data: the CLI each one runs as,
# and the app name it reports in Rex's OSC 7501 program status.  Adapters, CLI discovery
# and versioning, hooks and isolation recipes belong to a harness.  Which of them a
# machine actually has is decided per machine (see Config.availability).
HARNESS_INFO = {
    "claude": {"cli": "claude", "app": "claude-code", "name": "Claude Code",
               "efforts": ("low", "medium", "high", "xhigh", "max")},
    "codex": {"cli": "codex", "app": "codex", "name": "Codex",
              "efforts": ("minimal", "low", "medium", "high", "xhigh")},
    "antigravity": {"cli": "agy", "app": "antigravity", "name": "Antigravity",
                    "efforts": ("low", "medium", "high", "xhigh", "max")},
    # GitHub Copilot CLI (github/copilot-cli, 1.0.108; issue #2).  Its Rex app name is
    # unverified: it may not report OSC 7501 program status at all.
    "copilot": {"cli": "copilot", "app": "copilot", "name": "Copilot CLI",
                "efforts": ("none", "minimal", "low", "medium", "high", "xhigh", "max")},
}
HARNESSES = tuple(HARNESS_INFO)
# Before named participants (#43) a harness was also the only identity; kept as aliases.
AGENT_INFO = HARNESS_INFO
# The default participants: one per harness, with the harness's own name.  Configured
# participants (``participants`` in config.json) come on top; see Config.participants.
AGENTS = HARNESSES

# A participant's name is its identity: sender, mailbox, roster entry, reviewer.
PARTICIPANT_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
RESERVED_NAMES = frozenset({"human", "system"})
# What a participant entry may set.  Launch settings (everything but ``harness``) default
# to the harness's own ``peers.<harness>`` entry.
PARTICIPANT_KEYS = frozenset({"harness", "model", "effort", "command", "args", "web_search", "allow_mcp", "account",
                              "codex_home", "env", "offline_commands", "isolation_waiver", "only_when_named"})
# The account a participant's usage counts against, when it isn't the harness's default
# one (a wrapper command or args that sign in elsewhere).  Scopes usage blocks (#26, #43).
_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}")

# Up to 256 characters: a Bedrock inference-profile ARN with a long model id runs past 100
# (arn:aws:bedrock:<region>:<account>:inference-profile/global.anthropic.…-v1:0), #36.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,255}")

# A peer's own environment variables (``env`` in a peers or participants entry, #36): non-secret
# settings such as AWS_PROFILE, AWS_REGION and CLAUDE_CODE_USE_BEDROCK.  config.json is not a
# place for credentials (Home Manager puts it in the Nix store), so obvious secrets are refused:
# this catches common mistakes, it is not a guarantee.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_NAMES = frozenset({
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"})
_SECRET_NAME = re.compile(r"(?:^|_)(?:SECRET|PASSWORD|PASSWD|TOKEN|API_?KEY|ACCESS_KEY|PRIVATE_KEY)(?:_|$)",
                          re.IGNORECASE)
_SECRET_VALUE = re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{12,}|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
                           r"|-----BEGIN ")
# A configured value that is safe to quote in a notice (an AWS profile name).
ENV_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}")
_AWS_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d+")
# Set by agent-bus itself, or by a launch setting of its own.  PATH too: agent-bus finds and
# fingerprints the CLI on its own PATH, so the turn must launch the same one (use `command`).
# COPILOT_ALLOW_ALL and COPILOT_ASSISTED_APPROVAL are Copilot CLI's permission switches as
# environment variables (`copilot help environment`): a peer must never get them, nor
# COPILOT_WEB_FETCH_ALLOW_LOCALHOST, which lets web_fetch reach this machine's own services (#32).
_RESERVED_ENV = re.compile(r"AGENT_BUS_.*|CODEX_HOME|PATH|COPILOT_ALLOW_ALL|COPILOT_ASSISTED_APPROVAL"
                           r"|GITHUB_COPILOT_PROMPT_MODE_(?:REPO_HOOKS|WORKSPACE_MCP|EXTENSIONS)"
                           r"|COPILOT_WEB_FETCH_ALLOW_LOCALHOST")


@dataclass(frozen=True)
class Participant:
    """A named, separately addressable agent: an identity on the bus, run by a harness
    with its own launch settings (#43)."""
    name: str
    harness: str
    # Launch settings: the harness's ``peers`` entry with the participant's own on top.
    settings: dict = field(default_factory=dict, compare=False, hash=False)
    # The ``hosts`` alias of the machine that runs it (#18): None for one of this machine's.  A
    # remote participant has no launch settings here: its own machine's config decides them.
    host: str | None = None
    # Left out of every default roster (#479): it takes part only in what names it.
    only_when_named: bool = False

    @property
    def default(self) -> bool:
        """One of the built-in participants named after their harness."""
        return self.name == self.harness


def check_peer_settings(harness: str, settings: dict | None, who: str | None = None) -> dict:
    """Validate a {model, effort} mapping for a participant run by ``harness`` (named
    ``who`` in errors; the harness by default); returns only the keys that are set.
    Model names are restricted to a safe character set, and effort to the values that
    harness's CLI accepts."""
    who = who or harness
    if settings is None:
        return {}
    if not isinstance(settings, dict):
        raise ValueError(f"settings for {who} must be an object with model and/or effort")
    extra = set(settings) - {"model", "effort"}
    if extra:
        raise ValueError(f"unknown setting(s) for {who}: {', '.join(sorted(extra))} (expected model, effort)")
    out = {}
    model, effort = settings.get("model"), settings.get("effort")
    if model is not None:
        if not isinstance(model, str) or not _MODEL.fullmatch(model):
            raise ValueError(f"invalid model name for {who}: {model!r}")
        out["model"] = model
    if effort is not None:
        allowed = HARNESS_INFO[harness]["efforts"]
        if effort not in allowed:
            raise ValueError(f"invalid effort for {who}: {effort!r}; expected one of {', '.join(allowed)}")
        out["effort"] = effort
    return out


# Another machine whose agents can take turns in this machine's discussions (#18, agreed on
# agent-bus threads t-2f0477 P5 and t-77e421 P2): an alias in ``hosts``.  ``agent@alias`` names
# an agent there; a bare name is always one of this machine's.
HOST_ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
RESERVED_HOSTS = frozenset({"local"})
HOST_KEYS = frozenset({"transport", "target", "agent_bus", "identity_file", "ssh_args", "participants", "command"})
TRANSPORTS = ("ssh", "subprocess")
# What `ssh` is given as the machine to reach: [user@]host, never something it could take for an
# option.  And the remote agent-bus executable, which a remote shell parses: a plain path.
_SSH_TARGET = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,63}@)?[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
_REMOTE_EXE = re.compile(r"[A-Za-z0-9_./~][A-Za-z0-9_./+-]{0,1023}")


# What a host's ``ssh_args`` may hold.  ssh keeps the first value it is given for an `-o` option,
# but a short flag sets its option outright (`-A` after `-o ForwardAgent=no` forwards the agent;
# `-tt` asks for a PTY), so only flags and options that can't undo what agent-bus pins are taken:
# where the machine is, how its host key is checked, and the transport's algorithms.  Nothing
# that forwards, runs a command, sends environment, adds an identity or shares a connection.
SSH_FLAGS = frozenset({"-4", "-6"})
SSH_OPTION_KEYS = frozenset({
    "hostname", "port", "user", "hostkeyalias", "userknownhostsfile", "globalknownhostsfile",
    "stricthostkeychecking", "checkhostip", "addressfamily", "compression", "hostkeyalgorithms", "kexalgorithms",
    "ciphers", "macs", "pubkeyacceptedalgorithms", "ipqos", "tcpkeepalive"})
_SSH_VALUE = re.compile(r"[^\x00-\x1f\x7f]{1,1024}")


def check_ssh_args(args: tuple[str, ...], where: str = "ssh_args") -> tuple[str, ...]:
    """``args`` if every one is an allowed flag or option, else ValueError naming the first that
    isn't.  Forms: `-4`, `-6`, `-p <port>`, and `-o Key=Value` (two arguments) for a key in
    SSH_OPTION_KEYS; StrictHostKeyChecking may only be `yes` or `accept-new`."""
    allowed = (f"`-4`, `-6`, `-p <port>` and `-o Key=Value` for {', '.join(sorted(SSH_OPTION_KEYS))}")
    i = 0
    while i < len(args):
        a = args[i]
        if a in SSH_FLAGS:
            i += 1
            continue
        value = args[i + 1] if i + 1 < len(args) else None
        if a == "-p" and value is not None and value.isascii() and value.isdigit() and 0 < int(value) < 65536:
            i += 2
            continue
        if a == "-o" and value is not None:
            key, eq, v = value.partition("=")
            key = key.strip().lower()
            if eq and key in SSH_OPTION_KEYS and _SSH_VALUE.fullmatch(v):
                if key == "stricthostkeychecking" and v.strip().lower() not in ("yes", "accept-new"):
                    raise ValueError(f"{where}: StrictHostKeyChecking may only be `yes` or `accept-new` (the pipe "
                                     "never connects to a machine whose host key changed or can't be checked)")
                i += 2
                continue
            raise ValueError(f"{where}: `-o {value}` isn't taken; allowed: {allowed}")
        raise ValueError(f"{where}: {a!r} isn't taken (a short flag can turn forwarding or a terminal back on); "
                         f"allowed: {allowed}")
    return args


@dataclass(frozen=True)
class Host:
    """One ``hosts`` entry (#18): how this machine reaches another's `agent-bus remote-turn`."""
    alias: str
    transport: str
    target: str | None = None          # ssh: [user@]host
    agent_bus: str = "agent-bus"       # ssh: the remote executable (an absolute path where a
    #                                    non-interactive SSH PATH lacks it)
    identity_file: str | None = None   # ssh: the dedicated key
    ssh_args: tuple[str, ...] = ()     # ssh: more options, before the target
    # Names of that machine's named participants, and the harness each runs on there: what
    # lets ``codex-work@alias`` resolve without a network call.  Its built-in ones need none.
    participants: tuple[tuple[str, str], ...] = ()
    command: tuple[str, ...] = ()      # subprocess (tests, another account on this machine): the argv


def split_address(name: object) -> tuple[str, str | None]:
    """``agent@host`` as (agent, host); a bare name as (name, None)."""
    if not isinstance(name, str) or "@" not in name:
        return name, None  # type: ignore[return-value]
    agent, _, host = name.partition("@")
    return agent, host


def is_remote(name: object) -> bool:
    """Whether ``name`` is written as an address on another machine (``agent@host``)."""
    return isinstance(name, str) and "@" in name


# The harnesses whose reviewers' commands agent-bus runs itself (broker.py), when opted in (#17).
OFFLINE_COMMANDS_HARNESSES = ("antigravity", "claude")


def _check_launch(where: str, harness: str, entry: dict, who: str) -> None:
    """Reject a bad launch setting in a ``peers`` or ``participants`` entry when loading."""
    check_peer_settings(harness, {k: entry.get(k) for k in ("model", "effort")}, who)
    for key in ("web_search", "allow_mcp", "offline_commands"):
        if not isinstance(entry.get(key, True), bool):
            raise ValueError(f"{where}.{key} must be true or false")
    # agent-bus runs an Antigravity or Claude reviewer's commands itself, with no network (#17,
    # t-ea190e): the human's opt-in, accepting that, even where web search is on.
    if "offline_commands" in entry and harness not in OFFLINE_COMMANDS_HARNESSES:
        raise ValueError(f"{where}.offline_commands applies only to the "
                         f"{' and '.join(OFFLINE_COMMANDS_HARNESSES)} harnesses")
    # The isolation gate's evidence for one capability or both, waived (#32, t-b8903b): unsafe,
    # and logged on every turn it lets through.
    waiver = entry.get("isolation_waiver", [])
    if not (isinstance(waiver, list) and all(w in ("write", "mcp") for w in waiver) and len(set(waiver)) == len(waiver)):
        raise ValueError(f'{where}.isolation_waiver must be a list of "write" and/or "mcp"')
    if "command" in entry and not (isinstance(entry["command"], str) and entry["command"]):
        raise ValueError(f"{where}.command must be a non-empty string")
    if "args" in entry and not (isinstance(entry["args"], list) and all(isinstance(a, str) for a in entry["args"])):
        raise ValueError(f"{where}.args must be a list of strings")
    account = entry.get("account")
    if account is not None and not (isinstance(account, str) and _ACCOUNT.fullmatch(account)):
        raise ValueError(f"{where}.account must be a short label (letters, digits and ._@+-), got {account!r}")
    if "env" in entry:
        _check_env(where, entry["env"])
    if "codex_home" in entry:
        home = entry["codex_home"]
        if harness != "codex":
            raise ValueError(f"{where}.codex_home applies only to the codex harness")
        if not (isinstance(home, str) and home and os.path.isabs(os.path.expanduser(home))):
            raise ValueError(f"{where}.codex_home must be an absolute path (or start with ~), got {home!r}")


def _check_env(where: str, env: object) -> None:
    """A launch setting's ``env``: names and string values, no secrets.  Errors name the
    variable, never its value."""
    if not isinstance(env, dict):
        raise ValueError(f"{where}.env must be an object of variable names to string values")
    for name, value in env.items():
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ValueError(f"{where}.env: invalid variable name {name!r}")
        if _RESERVED_ENV.fullmatch(name):
            hint = {"CODEX_HOME": " (use codex_home)", "PATH": " (set command to the CLI's path)",
                    "COPILOT_ALLOW_ALL": " (headless Copilot turns stay read-only)",
                    "COPILOT_ASSISTED_APPROVAL": " (headless Copilot turns stay read-only)",
                    "GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS": " (headless Copilot turns don't run the checkout's hooks)",
                    "GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP": " (headless Copilot turns don't load the checkout's MCP servers)",
                    "GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS": " (headless Copilot turns don't load the checkout's extensions)",
                    "COPILOT_WEB_FETCH_ALLOW_LOCALHOST": " (headless Copilot turns don't fetch from this machine)",
                    }.get(name, "")
            raise ValueError(f"{where}.env.{name} is set by agent-bus itself{hint}")
        if name.upper() in _SECRET_NAMES or _SECRET_NAME.search(name):
            raise ValueError(f"{where}.env.{name} looks like a credential: config.json must not hold secrets. "
                             "Point at a profile instead (AWS_PROFILE, an SSO session or credential_process)")
        if not isinstance(value, str) or "\0" in value:
            raise ValueError(f"{where}.env.{name} must be a string")
        if _SECRET_VALUE.search(value):
            raise ValueError(f"{where}.env.{name} looks like it holds a credential: config.json must not hold "
                             "secrets")
        if name == "COPILOT_HOME" and not os.path.isabs(value):
            # Read from the turn's working directory, which is a review's copy of the head on
            # one turn and the scratch directory on another (#225): a relative home would move.
            raise ValueError(f"{where}.env.{name} must be an absolute path")
        if name in ("AWS_REGION", "AWS_DEFAULT_REGION") and not _AWS_REGION.fullmatch(value):
            raise ValueError(f"{where}.env.{name} is not an AWS region name like us-east-1")


def _truthy(value: str | None) -> bool:
    """How Claude Code reads a switch such as CLAUDE_CODE_USE_BEDROCK."""
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _home(path: str | None) -> str | None:
    """A configured ``codex_home`` as Codex is given it: only ``~`` expanded, since a lexical
    cleanup of ``..`` could pick another directory than a symlinked path really is."""
    return os.path.expanduser(path) if path else None


# Claude Code's own config directory holds its first-party login.
_CREDENTIAL_FILES = ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "CLAUDE_CONFIG_DIR", "HOME")


def _credential_key(env: dict) -> tuple:
    """What picks a Claude participant's credentials, as configured: Bedrock or not, which
    AWS profile, the AWS files that define it, and Claude Code's config directory."""
    return (_truthy(env.get("CLAUDE_CODE_USE_BEDROCK")), env.get("AWS_PROFILE") or None,
            *(env.get(k) or None for k in _CREDENTIAL_FILES))


def _same_home(path: str | None) -> str | None:
    """Where a ``codex_home`` really is, for telling whether two name the same home."""
    return os.path.realpath(os.path.expanduser(path)) if path else None


DEFAULTS = {
    "repos": [],
    "max_rounds": 4,
    "deadline_minutes": 30,
    "turn_timeout_s": 600,
    "initiator_grace_s": 180,
    "quota_cooldown_s": 900,
    "usage_warn_at": 0.8,
    "auto_resume_after_quota": True,
    "auto_resume_max": 3,
    "auto_restart_mcp": True,
    "max_messages": 60,
    "max_diff_bytes": 200_000,
    "max_snapshot_bytes": 256 * 1024 * 1024,
    "max_review_deps_files": 200_000,
    "max_review_deps_bytes": 1024 * 1024 * 1024,
    "review_followup_budget": 3,
    "self_hosted_reviews": [],
    "self_hosted_prompts": [],
    "self_hosted_build_timeout_s": 600,
    "writable_root": None,
    "writable_root_bytes": 0,
    "bwrap_path": None,
    "peers": {},
    "participants": {},
    "agents": None,
    "hosts": {},
}


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / fallback


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "agent-bus"


def shim_log_path(session_id: str) -> Path:
    """Where the restart shim of an MCP session logs its moves, and why it didn't move (#139)."""
    return state_dir() / "logs" / f"mcp-shim-{session_id}.log"


def config_path() -> Path:
    env = os.environ.get("AGENT_BUS_CONFIG")
    if env:
        return Path(env)
    return _xdg("XDG_CONFIG_HOME", ".config") / "agent-bus" / "config.json"


def db_path() -> Path:
    env = os.environ.get("AGENT_BUS_DB")
    return Path(env) if env else state_dir() / "bus.db"


@dataclass
class Config:
    # Allow-listed repos: a path, or {"path": ..., "web_search": false} to keep peers off the
    # web while they work in it (issue #54).
    repos: list = field(default_factory=list)
    max_rounds: int = 4
    deadline_minutes: int = 30
    turn_timeout_s: int = 600
    initiator_grace_s: int = 180
    # How long an out-of-usage agent is skipped when its CLI gave no reset time (#26).
    quota_cooldown_s: int = 900
    # Warn that an agent is close to its usage limit once a window is this full (#26).
    usage_warn_at: float = 0.8
    # Resume a thread parked by a usage limit once it resets, at most this many times (#26).
    auto_resume_after_quota: bool = True
    auto_resume_max: int = 3
    # Move a client's MCP server onto the installed build at its next idle tool call (#139).
    auto_restart_mcp: bool = True
    max_messages: int = 60
    max_diff_bytes: int = 200_000
    # The most a review's read-only snapshot of its pinned head may hold (#111); over it, a
    # sparse one (the changed files' directories), else none.  0 turns snapshots off.
    max_snapshot_bytes: int = 256 * 1024 * 1024
    # The most a review job copies of a repo's ``review_deps``, over all its directories (#445): files,
    # links and directories, and bytes.  A React Native app's flat node_modules is 102,396 and
    # 898 MiB (#478).
    max_review_deps_files: int = 200_000
    max_review_deps_bytes: int = 1024 * 1024 * 1024
    # Author follow-up requests on a review thread before agent-bus warns that the review is
    # running long (#71); a review still blocked after twice as many waits for the human.
    review_followup_budget: int = 3
    # Repos whose review jobs run the head's own build (#181), and otherwise take their prompt
    # text from the head; and repos that only take the head's prompt text (#138), never run
    # its code.  Paths, covering the repos under them too.  Off by default.
    self_hosted_reviews: list = field(default_factory=list)
    self_hosted_prompts: list = field(default_factory=list)
    # How long building a head may take (#181); 0 turns the builds off (prompts only, #138).
    self_hosted_build_timeout_s: int = 600
    # Writable participants (#17 stage 2): where change workspaces live, which must be storage of
    # its own with a hard size bound the operator provisions (docs/design/writable-participants.md):
    # a tmpfs with size=, or a dedicated filesystem, mounted there.  ``writable_root_bytes`` is the
    # most that storage may hold; the launch check refuses a bigger one.  Unset: no writable turns.
    writable_root: str | None = None
    writable_root_bytes: int = 0
    # The bwrap command turns are sandboxed with (#378, ``launcher``): an absolute path.  Unset:
    # the one in a fixed system place, or for Codex its own; never one found on PATH.
    bwrap_path: str | None = None
    # Per-agent overrides: {"claude": {"command": "/path/claude", "args": [...]}}
    peers: dict = field(default_factory=dict)
    # Named participants (#43): {"codex-mini": {"harness": "codex", "model": "...", ...}}.
    # The built-in names (claude, codex, antigravity) are always participants too.
    participants: dict = field(default_factory=dict)
    # Participants available on this machine.  None means detect them (see availability).
    agents: list | None = None
    # Other machines whose agents may be named as ``agent@alias`` (#18): {"air": {"transport":
    # "ssh", "target": "me@air", ...}}; see ``Host``.
    hosts: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Config":
        data = dict(DEFAULTS)
        path = config_path()
        if path.exists():
            data.update(json.loads(path.read_text()))
        known = {k: data[k] for k in DEFAULTS}
        conf = cls(**known)
        w = conf.usage_warn_at
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not 0 < w <= 1:
            raise ValueError("usage_warn_at must be a fraction above 0 and at most 1, e.g. 0.8")
        if not isinstance(conf.auto_resume_after_quota, bool):
            raise ValueError("auto_resume_after_quota must be true or false")
        if not isinstance(conf.auto_restart_mcp, bool):
            raise ValueError("auto_restart_mcp must be true or false")
        if isinstance(conf.auto_resume_max, bool) or not isinstance(conf.auto_resume_max, int) \
                or conf.auto_resume_max < 0:
            raise ValueError("auto_resume_max must be a whole number, 0 or more")
        m = conf.max_snapshot_bytes
        if isinstance(m, bool) or not isinstance(m, int) or m < 0:
            raise ValueError("max_snapshot_bytes must be a whole number of bytes, 0 or more (0 turns snapshots off)")
        for key in ("max_review_deps_files", "max_review_deps_bytes"):
            n = getattr(conf, key)
            if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                raise ValueError(f"{key} must be a whole number, 1 or more")
        b = conf.review_followup_budget
        if isinstance(b, bool) or not isinstance(b, int) or b < 1:
            raise ValueError("review_followup_budget must be a whole number, 1 or more")
        conf._repo_entries()  # reject a malformed repos entry when loading
        for key in ("self_hosted_reviews", "self_hosted_prompts"):
            paths = getattr(conf, key)
            if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
                raise ValueError(f"{key} must be a list of repo paths (non-empty strings)")
        t = conf.self_hosted_build_timeout_s
        if isinstance(t, bool) or not isinstance(t, int) or t < 0:
            raise ValueError("self_hosted_build_timeout_s must be a whole number of seconds, 0 or more "
                             "(0 turns the head builds off)")
        conf._check_writable_root()
        b = conf.bwrap_path
        if b is not None and (not isinstance(b, str) or not os.path.isabs(b)):
            raise ValueError("bwrap_path must be the absolute path of a bwrap (bubblewrap) executable, or null")
        if not isinstance(conf.peers, dict):
            raise ValueError("config `peers` must be an object keyed by harness")
        for agent, entry in conf.peers.items():  # reject a bad model/effort when loading
            if agent in HARNESS_INFO and isinstance(entry, dict):
                _check_launch(f"peers.{agent}", agent, entry, agent)
        named = conf._resolve_participants()
        conf.host_map()  # reject a malformed hosts entry when loading
        conf._check_codex_homes(named)
        conf._check_claude_credentials(named)
        for key in conf.peers:
            if key not in HARNESS_INFO and key in named:
                raise ValueError(f"peers.{key}: `peers` is keyed by harness; set {key}'s launch settings "
                                 f"under participants.{key}")
        return conf

    def _check_writable_root(self) -> None:
        """Reject a malformed writable root when loading; whether its storage is bounded is checked
        at every launch (writable.check_root), as a mount can change while agent-bus runs."""
        root, size = self.writable_root, self.writable_root_bytes
        if root is not None and (not isinstance(root, str) or not os.path.isabs(root)):
            raise ValueError("writable_root must be an absolute path, or null")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("writable_root_bytes must be a whole number of bytes, 0 or more")
        if root is not None and size == 0:
            raise ValueError("writable_root needs writable_root_bytes: the most its storage may hold")

    def _resolve_participants(self) -> dict[str, Participant]:
        """Every participant: the built-in one per harness, then the configured ones
        (sorted by name).  Validated as a whole, so a bad entry fails when loading."""
        raw = self.participants if self.participants is not None else {}
        if not isinstance(raw, dict):
            raise ValueError("config `participants` must be an object keyed by participant name")
        out: dict[str, Participant] = {}
        for h in HARNESSES:
            entry = raw[h] if h in raw else {}
            out[h] = self._participant(h, entry)
        for name in sorted(raw):
            if name not in out:
                out[name] = self._participant(name, raw[name])
        return out

    def _participant(self, name: object, entry: object) -> Participant:
        where = f"participants.{name}"
        if not isinstance(name, str) or not PARTICIPANT_NAME.fullmatch(name) or name in RESERVED_NAMES:
            raise ValueError(f"invalid participant name {name!r}: use 1-32 lowercase letters, digits and "
                             "hyphens, starting with a letter (not human or system)")
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        extra = set(entry) - PARTICIPANT_KEYS
        if extra:
            raise ValueError(f"unknown key(s) in {where}: {', '.join(sorted(extra))} "
                             f"(expected {', '.join(sorted(PARTICIPANT_KEYS))})")
        harness = entry.get("harness", name if name in HARNESS_INFO else None)
        if not isinstance(harness, str) or harness not in HARNESS_INFO:
            raise ValueError(f"{where}.harness must be one of {', '.join(HARNESSES)}, got {harness!r}")
        if name in HARNESS_INFO and harness != name:
            raise ValueError(f"participant {name!r} is the {name} harness's own name, so its harness must be {name}")
        if "allow_mcp" in entry and harness != "antigravity":
            raise ValueError(f"{where}.allow_mcp applies only to the antigravity harness")
        if not isinstance(entry.get("only_when_named", False), bool):
            raise ValueError(f"{where}.only_when_named must be true or false")
        _check_launch(where, harness, entry, name)
        base = self.peers.get(harness) if isinstance(self.peers.get(harness), dict) else {}
        own = {k: v for k, v in entry.items() if k not in ("harness", "only_when_named")}
        merged = {**base, **own}
        if isinstance(base.get("env"), dict) or isinstance(own.get("env"), dict):
            # Variable by variable: a participant adds to (or overrides) its harness's env.
            merged["env"] = {**(base.get("env") or {}), **(own.get("env") or {})}
        return Participant(name, harness, merged, only_when_named=entry.get("only_when_named", False))

    def _check_codex_homes(self, named: dict[str, Participant]) -> None:
        """Usage readings come from a participant's CODEX_HOME but are kept per harness and
        account (#66), so a home tells logins apart: a participant with another home than its
        harness's needs an account of its own, participants sharing such a home share an
        account, and no account label is used from two homes."""
        base = self.peers.get("codex") if isinstance(self.peers.get("codex"), dict) else {}
        # The harness's home as configured, not the worker's $CODEX_HOME: validation must not
        # depend on which process loads the config.
        default = _same_home(base.get("codex_home"))
        harness_account = base.get("account") or None
        home_of: dict[str | None, tuple[str, str | None]] = {}  # account -> (participant, home)
        account_of: dict[str, tuple[str, str | None]] = {}  # non-default home -> (participant, account)
        for name, p in named.items():
            if p.harness != "codex":
                continue
            home = _same_home(p.settings.get("codex_home"))
            home = None if home == default else home  # None: the harness's own home
            account = p.settings.get("account") or None
            # Its own label: one inherited from peers.codex names the harness's login, and may
            # have blocks stored under it already.
            if home is not None and (account is None or account == harness_account):
                raise ValueError(f"participants.{name}.codex_home is another Codex home than the codex harness's, "
                                 f"so it signs in to another account: set participants.{name}.account to a label "
                                 "of its own (usage limits are tracked per account)")
            if home is not None and home in account_of and account_of[home][1] != account:
                raise ValueError(f"participants {account_of[home][0]} and {name} share codex_home {home} but name "
                                 "different accounts")
            if account in home_of and home_of[account][1] != home:
                raise ValueError(f"participants {home_of[account][0]} and {name} use different Codex homes but the "
                                 f"same account {account or '(the default)'}: give each login its own account label")
            if home is not None:
                account_of.setdefault(home, (name, account))
            home_of.setdefault(account, (name, home))

    def _check_claude_credentials(self, named: dict[str, Participant]) -> None:
        """Like codex homes (#66): which provider and AWS profile a Claude participant uses
        tells logins apart (#36), and blocks (out of usage, expired credentials) are kept per
        harness and account.  So a participant whose configured CLAUDE_CODE_USE_BEDROCK or
        AWS_PROFILE differs from its harness's needs an account of its own, and one account
        label never names two credential selections."""
        base = self.peers.get("claude") if isinstance(self.peers.get("claude"), dict) else {}
        default = _credential_key(base.get("env") or {})
        harness_account = base.get("account") or None
        seen: dict[str | None, tuple[str, tuple]] = {}  # account -> (participant, credentials)
        for name, p in named.items():
            if p.harness != "claude":
                continue
            creds = _credential_key(p.settings.get("env") or {})
            account = p.settings.get("account") or None
            if creds != default and (account is None or account == harness_account):
                raise ValueError(f"participants.{name}.env selects other credentials than the claude harness's "
                                 f"(CLAUDE_CODE_USE_BEDROCK, AWS_PROFILE, AWS config files, CLAUDE_CONFIG_DIR or HOME), so set participants.{name}.account to a "
                                 "label of its own (usage limits and expired credentials are tracked per account)")
            if account in seen and seen[account][1] != creds:
                raise ValueError(f"participants {seen[account][0]} and {name} use different credentials "
                                 f"(CLAUDE_CODE_USE_BEDROCK, AWS_PROFILE, AWS config files, CLAUDE_CONFIG_DIR or HOME) but "
                                 "the same account "
                                 f"{account or '(the default)'}: give each its own account label")
            seen.setdefault(account, (name, creds))

    def participant_map(self) -> dict[str, Participant]:
        # Resolved on every call (it's a handful of entries): tests and callers may change
        # ``peers`` after loading.
        return self._resolve_participants()

    def host_map(self) -> dict[str, Host]:
        """The configured ``hosts`` (#18), validated as a whole."""
        raw = self.hosts if self.hosts is not None else {}
        if not isinstance(raw, dict):
            raise ValueError("config `hosts` must be an object keyed by host alias")
        return {alias: self._host(alias, raw[alias]) for alias in sorted(raw, key=str)}

    def _host(self, alias: object, entry: object) -> Host:
        where = f"hosts.{alias}"
        if not isinstance(alias, str) or not HOST_ALIAS.fullmatch(alias) or alias in RESERVED_HOSTS:
            raise ValueError(f"invalid host alias {alias!r}: use 1-63 lowercase letters, digits, dots, hyphens and "
                             "underscores, starting with a letter or digit (not `local`)")
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        extra = set(entry) - HOST_KEYS
        if extra:
            raise ValueError(f"unknown key(s) in {where}: {', '.join(sorted(extra))} "
                             f"(expected {', '.join(sorted(HOST_KEYS))})")
        transport = entry.get("transport", "ssh")
        if transport not in TRANSPORTS:
            raise ValueError(f"{where}.transport must be one of {', '.join(TRANSPORTS)}, got {transport!r}")

        def strings(key: str) -> tuple[str, ...]:
            value = entry.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) and v and "\0" not in v for v in value):
                raise ValueError(f"{where}.{key} must be a list of non-empty strings")
            return tuple(value)

        names = entry.get("participants", {})
        if not isinstance(names, dict):
            raise ValueError(f"{where}.participants must be an object of participant name to harness")
        for name, harness in names.items():
            if not isinstance(name, str) or not PARTICIPANT_NAME.fullmatch(name) or name in RESERVED_NAMES:
                raise ValueError(f"invalid participant name {name!r} in {where}.participants")
            if harness not in HARNESS_INFO:
                raise ValueError(f"{where}.participants.{name} must be one of {', '.join(HARNESSES)}, got {harness!r}")
            if name in HARNESS_INFO and harness != name:
                raise ValueError(f"{where}.participants.{name}: {name} is the {name} harness's own name")
        if transport == "subprocess":
            for key in ("target", "agent_bus", "identity_file", "ssh_args"):
                if key in entry:
                    raise ValueError(f"{where}.{key} applies only to the ssh transport")
            command = strings("command")
            if not command:
                raise ValueError(f"{where}.command must be the argv that runs `agent-bus remote-turn`")
            return Host(alias, transport, command=command, participants=tuple(sorted(names.items())))
        if "command" in entry:
            raise ValueError(f"{where}.command applies only to the subprocess transport")
        target = entry.get("target")
        if not isinstance(target, str) or not _SSH_TARGET.fullmatch(target):
            raise ValueError(f"{where}.target must be the machine to reach as [user@]host, got {target!r}")
        exe = entry.get("agent_bus", "agent-bus")
        if not isinstance(exe, str) or not _REMOTE_EXE.fullmatch(exe):
            raise ValueError(f"{where}.agent_bus must be the remote agent-bus executable: a plain name or path "
                             f"(letters, digits and ./_+-, `~` first for the home directory), got {exe!r}")
        ident = entry.get("identity_file")
        if ident is not None and (not isinstance(ident, str) or "\0" in ident
                                  or not (ident.startswith("/") or ident.startswith("~/"))):
            # ssh runs elsewhere than this process (and skips a key it can't find, falling
            # back to the user's own keys): a relative path would name a different file there.
            raise ValueError(f"{where}.identity_file must be the absolute path of a private key (or start with "
                             f"`~/`), got {ident!r}")
        return Host(alias, transport, target=target, agent_bus=exe, identity_file=ident,
                    ssh_args=check_ssh_args(strings("ssh_args"), f"{where}.ssh_args"),
                    participants=tuple(sorted(names.items())))

    def host(self, alias: str) -> Host:
        found = self.host_map().get(alias) if isinstance(alias, str) else None
        if found is None:
            known = ", ".join(self.host_map()) or "none"
            raise ValueError(f"unknown host {alias!r}: configure it under `hosts` (configured: {known})")
        return found

    def remote_participant(self, name: str, role: str = "participant") -> Participant:
        """``agent@host`` (#18) as a participant, with no network call: its host must be a
        ``hosts`` alias, and its agent one of that machine's built-in participants or a name
        that host's ``participants`` gives a harness.  That machine decides its availability
        and launch settings (``remote.probe``)."""
        agent, alias = split_address(name)
        host = self.host(alias or "")
        harness = dict(host.participants).get(agent, agent if agent in HARNESS_INFO else None)
        if harness is None:
            raise ValueError(f"unknown {role} {name!r}: {agent!r} is neither a built-in agent "
                             f"({', '.join(HARNESSES)}) nor named in hosts.{alias}.participants")
        return Participant(name, harness, {}, host=host.alias)

    def participant(self, name: str, role: str = "participant") -> Participant:
        """One of **this machine's** participants; ValueError for a name nobody configured.
        Never an ``agent@host`` address: what identifies a local session, builds a local
        adapter or reads launch settings asks this, so an address can't stand in for a
        participant here.  ``peer`` is for the few places that take one on another machine."""
        if is_remote(name):
            raise ValueError(f"{name!r} is an agent on another machine, not a {role} of this one")
        found = self.participant_map().get(name) if isinstance(name, str) else None
        if found is None:
            raise ValueError(f"unknown {role} {name!r}; expected one of {', '.join(self.participant_map())}")
        return found

    def peer(self, name: str, role: str = "participant") -> Participant:
        """A participant here, or ``agent@host`` on a configured host (#18,
        ``remote_participant``): who may be a discussion's headless peer."""
        return self.remote_participant(name, role) if is_remote(name) else self.participant(name, role)

    def is_participant(self, name: object) -> bool:
        """Whether ``name`` is one of this machine's participants.  Never an ``agent@host``
        address: only what takes remote peers asks ``is_peer`` instead."""
        return isinstance(name, str) and name in self.participant_map()

    def is_peer(self, name: object) -> bool:
        """A participant here, or a well-formed address of one on a configured host (#18)."""
        if not is_remote(name):
            return self.is_participant(name)
        try:
            self.remote_participant(name)  # type: ignore[arg-type]
        except ValueError:
            return False
        return True

    def harness_of(self, name: str) -> str:
        return self.peer(name).harness

    def launch(self, name: str) -> dict:
        """``name``'s launch settings (command, args, model, effort, web_search, ...)."""
        # An address has none here: its own machine's config decides them (#18).
        return self.peer(name).settings

    def peer_command(self, agent: str, default: str | None = None) -> str:
        p = self.participant(agent)
        return os.path.expanduser(p.settings.get("command", default or HARNESS_INFO[p.harness]["cli"]))

    def availability(self) -> dict[str, dict]:
        """For each participant: whether this machine has it, and why.

        With ``agents`` set in the config, that list of participant names is
        authoritative.  Otherwise a participant is available when its harness's CLI
        (its ``command``, the harness's ``peers.<harness>.command``, or the default name
        on PATH) can be found.  Being signed in isn't checked.
        """
        out = {}
        names = self.participant_map()
        if self.agents is not None:
            if not isinstance(self.agents, list):
                raise ValueError(f"config `agents` must be a list of participant names, got {type(self.agents).__name__}")
            unknown = [a for a in self.agents if not isinstance(a, str) or a not in names]
            if unknown:
                raise ValueError(f"unknown participant(s) in config `agents`: {', '.join(map(str, unknown))}; "
                                 f"known: {', '.join(names)}")
            for a in names:
                on = a in self.agents
                out[a] = {"available": on, "reason": "listed in config `agents`" if on
                          else "not listed in config `agents`"}
            return out
        for a in names:
            cmd = self.peer_command(a)
            found = shutil.which(cmd)
            out[a] = {"available": bool(found),
                      "reason": f"found {found}" if found else f"`{cmd}` not found on PATH"}
        return out

    def available_agents(self) -> list[str]:
        return [a for a, v in self.availability().items() if v["available"]]

    def default_agents(self) -> list[str]:
        """The available agents a request that names none gets: all but those that take part only
        when named (``only_when_named``, #479)."""
        named = self.participant_map()
        return [a for a in self.available_agents() if not named[a].only_when_named]

    def uses_only_when_named(self) -> bool:
        """Whether any participant sets ``only_when_named``, which an older build can't load."""
        return any("only_when_named" in e for e in (self.participants or {}).values())

    def require_available(self, agent: str, role: str = "agent") -> None:
        if is_remote(agent):
            # Its own machine says whether it is available: the admission probe and every turn
            # ask it (``remote``).  Here only the address has to resolve.
            self.remote_participant(agent, role)
            return
        info = self.availability().get(agent) if isinstance(agent, str) else None
        if info is None:
            raise ValueError(f"unknown {role} {agent!r}; expected one of {', '.join(self.participant_map())}")
        if not info["available"]:
            from .db import BusError
            raise BusError("AGENT_UNAVAILABLE", f"{agent} isn't available on this machine ({info['reason']}); "
                           f"available: {', '.join(self.available_agents()) or 'none'}")

    def check_settings(self, agent: str, settings: dict | None) -> dict:
        """check_peer_settings for participant ``agent`` (by its harness's rules)."""
        return check_peer_settings(self.harness_of(agent), settings, agent)

    def peer_settings(self, agent: str, override: dict | None = None) -> dict:
        """Model and effort for ``agent``'s headless turns: its participant entry (on top of
        config ``peers.<harness>``), then a per-thread override on top.  Empty means the
        CLI's own defaults."""
        base = self.launch(agent)
        merged = {k: base[k] for k in ("model", "effort") if base.get(k) is not None}
        merged.update(self.check_settings(agent, override))
        return self.check_settings(agent, merged)

    def web_search(self, agent: str, repo: str | os.PathLike | None = None,
                   read_repos: list[str] | tuple = ()) -> bool:
        """Whether ``agent``'s headless turns may search the web (issue #46): on unless
        config sets ``web_search = false`` for it (or for its harness in ``peers``), or for
        an allow-listed ``repos`` entry that covers ``repo`` (issue #54) or any of the
        thread's ``read_repos`` (#118)."""
        if any(r is not None and not self.repo_web_search(r) for r in (repo, *read_repos)):
            return False
        return self.launch(agent).get("web_search", True) is not False

    def peer_args(self, agent: str) -> list[str]:
        return list(self.launch(agent).get("args", []))

    def account(self, agent: str) -> str | None:
        """The account label ``agent``'s usage counts against, if configured."""
        return self.launch(agent).get("account") or None

    def codex_home(self, agent: str) -> str | None:
        """The CODEX_HOME ``agent``'s turns run with, if configured (#66); None leaves the
        child the worker's own (``$CODEX_HOME``, else ``~/.codex``)."""
        return _home(self.launch(agent).get("codex_home"))

    def peer_env(self, agent: str) -> dict[str, str]:
        """The environment variables ``agent``'s turns get on top of the worker's own (#36)."""
        return dict(self.launch(agent).get("env") or {})

    def effective_env(self, agent: str, name: str) -> str | None:
        """``name`` as ``agent``'s CLI is given it: its configured env, else the worker's.
        (A CLI may still set it from its own settings, which agent-bus doesn't read.)"""
        env = self.peer_env(agent)
        return env[name] if name in env else os.environ.get(name)

    def bedrock(self, agent: str) -> bool:
        """Whether ``agent`` runs Claude Code on Amazon Bedrock, as far as agent-bus can tell."""
        if is_remote(agent):
            return False  # its own machine's environment decides, which isn't read from here (#18)
        return self.harness_of(agent) == "claude" and _truthy(self.effective_env(agent, "CLAUDE_CODE_USE_BEDROCK"))

    def aws_region(self, agent: str) -> str | None:
        return self.effective_env(agent, "AWS_REGION") or self.effective_env(agent, "AWS_DEFAULT_REGION") or None

    def aws_profile(self, agent: str) -> str | None:
        return self.effective_env(agent, "AWS_PROFILE") or None

    def _repo_entries(self) -> list[dict]:
        """``repos`` as {"path", "web_search"?, "peer_commands"?, "review_path"?, "review_deps"?,
        "peer_writes"?}
        entries: a bare string is a path."""
        if not isinstance(self.repos, list):
            raise ValueError("config `repos` must be a list of paths or "
                             "{path, web_search, peer_commands, review_path, review_deps, peer_writes} objects")
        out = []
        for i, entry in enumerate(self.repos):
            if isinstance(entry, str):
                entry = {"path": entry}
            where = f"repos[{i}]"
            if not isinstance(entry, dict):
                raise ValueError(f"{where} must be a path or an object with `path` (and `web_search`)")
            extra = set(entry) - {"path", "web_search", "peer_commands", "review_path", "review_deps", "peer_writes"}
            if extra:
                raise ValueError(f"unknown key(s) in {where}: {', '.join(sorted(extra))} "
                                 "(expected path, web_search, peer_commands, review_path, review_deps, peer_writes)")
            if not isinstance(entry.get("path"), str) or not entry["path"]:
                raise ValueError(f"{where}.path must be a non-empty string")
            for key in ("web_search", "peer_commands"):
                if not isinstance(entry.get(key, True), bool):
                    raise ValueError(f"{where}.{key} must be true or false")
            if "review_path" in entry:
                _check_review_path(entry["review_path"], f"{where}.review_path")
            if "review_deps" in entry:
                _check_review_deps(entry["review_deps"], f"{where}.review_deps")
            if "peer_writes" in entry and (not isinstance(entry["peer_writes"], list) or not all(
                    isinstance(n, str) and n for n in entry["peer_writes"])):
                raise ValueError(f"{where}.peer_writes must be a list of participant names")
            out.append(entry)
        return out

    def _covering(self, repo: str | os.PathLike) -> list[dict]:
        """The ``repos`` entries that ``repo`` is, or is inside."""
        return [entry for entry in self._repo_entries() if _within(repo, entry["path"])]

    def repo_allowed(self, repo: str | os.PathLike) -> bool:
        return bool(self._covering(repo))

    def repo_web_search(self, repo: str | os.PathLike) -> bool:
        """False when any allow-listed entry covering ``repo`` turns peer web search off:
        an entry can only turn it off, so the most restrictive one wins (issue #54)."""
        return all(e.get("web_search", True) for e in self._covering(repo))

    def peer_commands(self, repo: str | os.PathLike) -> bool:
        """Whether a review's peers in ``repo`` may run commands in a disposable writable copy of
        its pinned head (#17): only when an entry covering it says ``peer_commands: true`` and
        none says false.  Off by default."""
        values = [e["peer_commands"] for e in self._covering(repo) if "peer_commands" in e]
        return bool(values) and all(values)

    def peer_writes(self, repo: str | os.PathLike) -> list[str]:
        """The participants that may write a change in ``repo`` (#17 stage 2,
        docs/design/writable-participants.md "Opt-in"): ``peer_writes`` of the entry for exactly
        ``repo``'s canonical root, never a parent's (writing is a bigger grant than running
        commands), and only while ``peer_commands`` is on for it too (a writable turn is a
        command turn).  Off by default."""
        real = os.path.realpath(os.path.expanduser(str(repo)))
        own = [e for e in self._repo_entries() if os.path.realpath(os.path.expanduser(e["path"])) == real]
        if not own or not self.peer_commands(real):
            return []
        names = [n for e in own for n in e.get("peer_writes") or []]
        return list(dict.fromkeys(n for n in names if all(n in (e.get("peer_writes") or []) for e in own)))

    def uses_peer_writes(self) -> bool:
        """Whether any ``repos`` entry sets ``peer_writes``, or ``writable_root`` is set: a worker
        from before writable turns can't load the key, and its command turns wouldn't mask the
        writable root (headbuild's "writable" feature)."""
        return bool(self.writable_root) or any("peer_writes" in e for e in self._repo_entries())

    def uses_peer_commands(self) -> bool:
        """Whether any ``repos`` entry sets ``peer_commands``: a worker from before #17 can't load
        such a config (it refuses unknown keys), so a head build must know the key."""
        return any("peer_commands" in e for e in self._repo_entries())

    def review_path(self, repo: str | os.PathLike) -> list[str]:
        """The directories a review turn that runs commands in ``repo`` may put first on its
        commands' PATH (#307), as the human set them up (a venv's ``bin``, a toolchain, a Nix
        package's ``bin``), with ``~`` expanded: from the most specific entry covering ``repo``
        that sets ``review_path`` (an empty list clears a parent's).  agent-bus builds and
        installs nothing; ``[]`` when unset or when ``peer_commands`` is off for ``repo``."""
        return [os.path.expanduser(d) for d in self._review_setting(repo, "review_path")]

    def _review_setting(self, repo: str | os.PathLike, key: str) -> list:
        """The list ``key`` of the most specific entry covering ``repo`` that sets it; ``[]`` when
        none does, or ``peer_commands`` is off for ``repo``."""
        setting = [e for e in self._covering(repo) if key in e] if self.peer_commands(repo) else []
        return max(setting, key=lambda e: len(os.path.realpath(os.path.expanduser(e["path"]))))[key] if setting else []

    def sets(self, repo: str | os.PathLike, key: str) -> bool:
        """Whether any entry covering ``repo`` has ``key``, an empty list included (#467)."""
        return any(key in e for e in self._covering(repo))

    def review_deps(self, repo: str | os.PathLike) -> list[dict]:
        """The ignored directories of installed dependencies a review turn that runs commands in
        ``repo`` may read, each with the lockfile that governs it (#445, deps.py):
        ``{"dir": "node_modules", "lockfile": "package-lock.json"}``, relative to the repo's root.
        Inherited and cleared as ``review_path`` is."""
        return self._review_setting(repo, "review_deps")

    def uses_review_deps(self) -> bool:
        """Whether any ``repos`` entry sets ``review_deps``, which an older build can't load."""
        return any("review_deps" in e for e in self._repo_entries())

    def offline_commands(self, name: str) -> bool:
        """Whether the human lets ``name`` (an Antigravity or Claude participant) run commands in a
        review's writable copy through agent-bus, with no network (``offline_commands``, #17,
        t-ea190e)."""
        try:
            return self.launch(name).get("offline_commands") is True
        except (KeyError, ValueError):
            return False

    def uses_offline_commands(self, harness: str | None = None) -> bool:
        """Whether any participant (on ``harness``, if given) sets ``offline_commands``: a worker
        from before it ignores it, and one from before Claude's can't load it on a Claude one."""
        return any(self.offline_commands(n) for n in self.participant_map()
                   if harness is None or self.harness_of(n) == harness)

    def uses_review_path(self) -> bool:
        """Whether any ``repos`` entry sets ``review_path``: a worker from before #307 can't load
        such a config (it refuses unknown keys), so a head build must know the key."""
        return any("review_path" in e for e in self._repo_entries())

    def self_hosted(self, repo: str | os.PathLike) -> bool:
        """Whether a review in ``repo`` takes its prompt text from the head (#138), at least:
        ``repo`` is, or is inside, a ``self_hosted_reviews`` or ``self_hosted_prompts`` path."""
        return any(_within(repo, root) for root in self.self_hosted_reviews + self.self_hosted_prompts)

    def self_hosted_review(self, repo: str | os.PathLike) -> bool:
        """Whether a review job in ``repo`` may run the head's own build (#181): only
        ``self_hosted_reviews`` grants that, never the older prompts-only key."""
        return any(_within(repo, root) for root in self.self_hosted_reviews)

    def head_builds(self, repo: str | os.PathLike) -> bool:
        """Whether a review in ``repo`` tries the head's own build (#181)."""
        return self.self_hosted_review(repo) and self.self_hosted_build_timeout_s > 0

    def web_search_off_repos(self) -> list[str]:
        """The allow-listed paths whose peers may not search the web, as configured."""
        return [e["path"] for e in self._repo_entries() if e.get("web_search") is False]


# A repo entry's ``review_path`` (#307): at most this many directories, this many characters in all.
REVIEW_PATH_MAX_DIRS = 32
REVIEW_PATH_MAX_CHARS = 4096


def _check_review_path(value, where: str) -> None:
    """Raises ValueError unless ``value`` is a list of absolute directories (after ``~``), each
    without the PATH separator or control characters, within the caps: each goes into a shell
    prefix in the prompt (``PATH=<dir>:...:"$PATH"``) and the commands' PATH."""
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of absolute directories")
    if len(value) > REVIEW_PATH_MAX_DIRS:
        raise ValueError(f"{where} has more than {REVIEW_PATH_MAX_DIRS} directories")
    if sum(len(d) for d in value if isinstance(d, str)) > REVIEW_PATH_MAX_CHARS:
        raise ValueError(f"{where} is longer than {REVIEW_PATH_MAX_CHARS} characters in all")
    for i, d in enumerate(value):
        if not isinstance(d, str) or not d:
            raise ValueError(f"{where}[{i}] must be a non-empty string")
        if os.pathsep in d or any(ord(c) < 32 or ord(c) == 127 for c in d):
            raise ValueError(f"{where}[{i}] may not contain {os.pathsep!r} or control characters")
        if not os.path.isabs(os.path.expanduser(d)):
            raise ValueError(f"{where}[{i}] must be an absolute path (or start with ~)")


# A repo entry's ``review_deps`` (#445): at most this many directories.
REVIEW_DEPS_MAX = 32


def _check_review_deps(value, where: str) -> None:
    """Raises ValueError unless ``value`` is a list of {"dir", "lockfile"}, each a plain path below
    the repo's root, no directory in another."""
    if not isinstance(value, list) or len(value) > REVIEW_DEPS_MAX:
        raise ValueError(f"{where} must be a list of at most {REVIEW_DEPS_MAX} {{dir, lockfile}} objects")
    for i, e in enumerate(value):
        if not isinstance(e, dict) or set(e) != {"dir", "lockfile"}:
            raise ValueError(f"{where}[{i}] must be an object with `dir` and `lockfile`")
        for key, p in e.items():
            if (not isinstance(p, str) or not p.isprintable() or len(p) > 1024
                    or any(part in ("", ".", "..", ".git", ".jj") for part in p.split("/"))):
                raise ValueError(f"{where}[{i}].{key} must be a path relative to the repo's root, "
                                 "such as node_modules, with no . or .. in it")
    dirs = [e["dir"] + "/" for e in value]
    if any(a.startswith(b) for i, a in enumerate(dirs) for j, b in enumerate(dirs) if i != j):
        raise ValueError(f"{where} names a directory twice, or one inside another")


def _within(path: str | os.PathLike, root: str) -> bool:
    """Whether ``path`` is ``root`` or inside it, after ~ and symlinks."""
    real = os.path.realpath(os.path.expanduser(str(path)))
    top = os.path.realpath(os.path.expanduser(root))
    return real == top or real.startswith(top.rstrip(os.sep) + os.sep)


def _is_bare_git(d: Path) -> bool:
    return (d.name != ".git" and (d / "HEAD").is_file() and (d / "objects").is_dir()
            and ((d / "refs").is_dir() or (d / "reftable").is_dir()))


def vcs(path: str | os.PathLike) -> str | None:
    """Which tool manages the nearest repo containing ``path``: "jj" when its
    root has a ``.jj`` directory and jj is installed (colocated jj+git repos
    count), "git" for a git repo (including bare repos, or a colocated repo
    without jj installed), None outside any repo.  Decided from the filesystem,
    so a plain git repo never spawns jj."""
    p = Path(os.path.realpath(os.path.expanduser(str(path))))
    for d in (p, *p.parents):
        has_jj = (d / ".jj").is_dir()
        has_git = (d / ".git").exists() or _is_bare_git(d)
        if has_jj or has_git:
            if has_jj and shutil.which("jj"):
                return "jj"
            return "git" if has_git else None
    return None


def repo_root(path: str | os.PathLike) -> str:
    """Return the jj or git root containing ``path``, or ``path`` itself."""
    path = os.path.realpath(os.path.expanduser(str(path)))
    kind = vcs(path)
    if kind == "jj":
        cmds = (["jj", "root", "--ignore-working-copy"],)
    elif kind == "git":
        cmds = (["git", "rev-parse", "--show-toplevel"],
                ["git", "rev-parse", "--is-bare-repository", "--absolute-git-dir"])
    else:
        return path
    for cmd in cmds:
        try:
            out = subprocess.run(cmd, cwd=path, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if out.returncode == 0 and out.stdout.strip():
            lines = out.stdout.strip().splitlines()
            if "--is-bare-repository" in cmd:
                if len(lines) == 2 and lines[0] == "true":
                    return lines[1]
            else:
                return lines[0]
    return path


def checkout_state(repo: str) -> str:
    """Whether a thread's stored repo path (``repo_root``'s answer when the thread started, so a
    real path) still holds that checkout (#344): "present" (a directory, not a symlink, whose
    real path and repo root are still ``repo``), "gone" (nothing there, and its parents still
    resolve to the same real path: a deleted jj workspace) or "replaced" (anything else: a
    symlink, a file, a moved parent or one that is now a file, or a directory now inside
    another repo).  A directory recreated at the same path counts as present: the allowlist
    names paths, and only a harness not known to resume elsewhere would still start its debrief in
    the checkout (Worker.turn)."""
    if not os.path.lexists(repo):
        # Missing, not shadowed: its nearest existing ancestor is still a real directory.
        up = os.path.dirname(repo)
        while up != os.path.dirname(up) and not os.path.lexists(up):
            up = os.path.dirname(up)
        ok = os.path.isdir(up) and not os.path.islink(up) and os.path.realpath(repo) == repo
        return "gone" if ok else "replaced"
    if os.path.islink(repo) or not os.path.isdir(repo) or os.path.realpath(repo) != repo:
        return "replaced"
    return "present" if repo_root(repo) == repo else "replaced"


def _launched_from() -> str | None:
    """The resolved path of the installed `agent-bus` script this process started as, if any."""
    argv0 = sys.argv[0] if sys.argv else ""
    name = os.path.basename(argv0)
    if name == ".agent-bus-wrapped":
        # Nix's wrapProgram: bin/agent-bus sets PATH and execs bin/.agent-bus-wrapped, which
        # is what argv[0] names (#89).  The wrapper is the installed script.
        argv0 = os.path.join(os.path.dirname(argv0), "agent-bus")
    elif not name.startswith("agent-bus"):
        return None
    return os.path.realpath(argv0) if os.access(argv0, os.X_OK) else None


def _wrapped() -> bool:
    """Whether this process runs Nix's wrapProgram'd script (bin/.agent-bus-wrapped).  The
    wrapped script may set sys.argv[0] to the wrapper's own path, so the interpreter's
    original argv is checked too (#139)."""
    names = (sys.argv[:1] if sys.argv else []) + list(getattr(sys, "orig_argv", [])[:3])
    return any(os.path.basename(n) == ".agent-bus-wrapped" for n in names)


def own_wrapped_bin() -> str | None:
    """This build's bin directory when it was started through a Nix wrapper, which put it
    first on this process's PATH (and on its children's): an upgrade can't be seen past it."""
    return os.path.dirname(_LAUNCHED_FROM) if _LAUNCHED_FROM and _wrapped() else None


def wrapper_path_dirs() -> set[str]:
    """The directories this build's Nix wrapper added to PATH (its own bin, its Python
    dependencies' and git's/jj's), read from the wrapper script; just its own bin if that
    can't be read, and nothing when not started through one.  A newer build's wrapper adds
    its own, so a child of another build must not inherit these (#139)."""
    own = own_wrapped_bin()
    if not own:
        return set()
    dirs = {own}
    try:
        with open(os.path.join(own, "agent-bus"), errors="replace") as f:
            text = f.read(1 << 20)
    except OSError:
        return dirs
    for line in text.splitlines():
        if "PATH" in line:
            for value in re.findall(r"'(/nix/store/[^']+)'", line):  # makeBinPath joins several with ':'
                dirs.update(os.path.realpath(d) for d in value.split(os.pathsep) if d)
    return dirs


def installed() -> str | None:
    """The installed `agent-bus` now, resolved: ``AGENT_BUS_INSTALLED`` when the client's MCP
    entry names a stable path for it (the Home Manager profile's bin/agent-bus, which the
    client's PATH may lack), else the one on PATH."""
    stable = os.environ.get("AGENT_BUS_INSTALLED")
    if stable and os.path.isfile(stable) and os.access(stable, os.X_OK):
        return os.path.realpath(stable)
    return _on_path()


def _on_path() -> str | None:
    """The `agent-bus` a new shell would run, resolved.  When started through a Nix wrapper,
    skips this build's own bin directory: the wrapper put it first on this process's PATH,
    which would hide an upgrade (#89).  Any other launch takes PATH as it is."""
    own = own_wrapped_bin()
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d or (own and os.path.realpath(d) == own):
            continue
        exe = os.path.join(d, "agent-bus")
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return os.path.realpath(exe)
    return None


# Resolved once at startup: a link argv[0] went through (a profile's bin/agent-bus) may move
# to another build while this process keeps running the one it started with.
_LAUNCHED_FROM = _launched_from()


def self_command() -> list[str]:
    """How to re-invoke this program (used to spawn workers and viewers)."""
    env = os.environ.get("AGENT_BUS_BIN")
    if env:
        return [env]
    # The build this process started as, while it's still installed (cleanup can remove it).
    if _LAUNCHED_FROM and os.access(_LAUNCHED_FROM, os.X_OK):
        return [_LAUNCHED_FROM]
    found = shutil.which("agent-bus")
    if found:
        return [found]
    return [sys.executable, "-m", "agent_bus"]


def own_command() -> list[str]:
    """How to start this very build, for a process that must read what this one wrote (a Claude
    command turn's MCP server, which reads its grant: #17): the script this process started as,
    else this interpreter running this package.  Never ``AGENT_BUS_BIN``, which a head build's
    worker is given to start the *installed* build (``headbuild.child_env``).  The module launch
    takes ``-P``: started in a reviewed copy, it must not import an ``agent_bus`` from there."""
    if _LAUNCHED_FROM and os.access(_LAUNCHED_FROM, os.X_OK):
        return [_LAUNCHED_FROM]
    return [sys.executable, "-P", "-m", "agent_bus"]


def stale_build(auto_restart: bool = False, shim_log: str | None = None) -> dict | None:
    """When this process runs a different agent-bus install than the `agent-bus` on PATH.

    After an upgrade, a long-lived MCP server keeps running the build it started with (and
    spawns its workers from that build) until its client restarts it, or, under the restart
    shim (``auto_restart``, #139), until its next tool call made while no other is running.
    Compares the path this process started from, resolved at startup, with PATH's
    `agent-bus` resolved now; None when they match or either can't be told (not started as
    an installed `agent-bus` script, or none on PATH).
    """
    on_path = installed() if _LAUNCHED_FROM else None
    if not on_path or _LAUNCHED_FROM == on_path:
        return None
    if auto_restart:
        why = (f"{shim_log} says why it didn't move" if shim_log
               else "the new build failed to start (see the client's MCP log)")
        hint = ("This agent-bus MCP server is a different build from the agent-bus on PATH (likely "
                "started before an upgrade). It moves onto the installed build by itself at a tool call "
                f"made while no other agent-bus call is running. If it stays stale, tell the user: {why}.")
    else:
        hint = ("This agent-bus MCP server is a different build from the agent-bus on PATH "
                "(likely started before an upgrade), and the review workers it starts use it "
                "too. Tell the user to restart it: /reload-plugins in Claude Code, or restart "
                "the client.")
    return {"running": _LAUNCHED_FROM, "on_path": on_path, "hint": hint}
