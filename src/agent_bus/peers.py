"""Headless adapters for the three agent CLIs.

Each adapter builds a read-only command line for a first turn or a resumed
turn, and parses the CLI's streaming JSON into progress events, the final
response text and the external session id used to resume next round.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import config as cfg
from . import broker, headsearch, launcher, openpage, snapshot
from .config import Config
from .db import BusError, new_uuid
from .prompts import (AGY_CALL_COMMANDS, AGY_CALL_PAGES, AGY_CALL_SEARCH, AGY_HEADLESS, AGY_HEADLESS_COMMANDS,
                      AGY_HEADLESS_COMMANDS_NO_WEB, AGY_HEADLESS_COMMANDS_PAGES, AGY_HEADLESS_NO_WEB,
                      AGY_HEADLESS_PAGES, AGY_HEADLESS_SEARCH, AGY_HEADLESS_SEARCH_NO_WEB, AGY_HEADLESS_SEARCH_PAGES,
                      AGY_NO_GRANT,
                      COPILOT_HEADLESS, HEADLESS)

# argv entries above this size go through stdin or a file instead.
MAX_ARG = 100_000
# Check-ins (#292): none with less than this left of the turn (the wrap-up turn covers a pass
# that runs out), and how long a CLI with a stream-json stdin gets to exit after its result.
CHECKIN_MIN_LEFT_S = 60.0
STDIN_GRACE_S = 5.0
# How long a CLI gets to answer the startup questions written before its prompt (``Invocation.handshake``).
HANDSHAKE_S = 60.0


# The grant path of an Antigravity debrief that keeps its last pass's profile (#442): it names no
# grant, whatever is on disk, since both loaders take only a file under agent-bus's work root
# (``broker.load_spec``, ``headsearch.load_grant``).  So the turn's agent-bus server has the pass's
# own tools, and refuses every call of them (``openpage.load_grant`` too).
NO_GRANT = "/dev/null"


class PeerSetupError(Exception):
    """The peer can't be started safely (e.g. its integrations can't be isolated)."""


class SearchUnbound(PeerSetupError):
    """A search or page launch (headsearch.py, openpage.py) can't be bound to what its gate
    checked: the worker runs the turn on the plugin-free read-only profile instead (``TurnResult.search_unbound``)."""


@dataclass
class TurnResult:
    ok: bool
    text: str = ""
    external_id: str | None = None
    error: str | None = None
    timed_out: bool = False
    # Token counts from the CLI's own terminal usage report; a counter it didn't give is absent.
    # For an adapter with ``session_usage`` they are the session's running total, not this
    # turn's (the worker works out the turn's share).
    usage: dict | None = None
    # The CLI exited normally but its output lacked what agent-bus needs (a reply, a
    # session id): its format probably changed (issue #32, PEER_FORMAT_CHANGED).
    format_changed: bool = False
    # The turn didn't start because its search or page launch couldn't be bound to what the gate checked
    # (``SearchUnbound``): the worker runs it on the plugin-free read-only profile instead.
    search_unbound: bool = False
    # Set only on a failed turn that the CLI said was out of usage (issue #26, agreed on
    # agent-bus thread t-3e260b): {"resets_at": epoch | None, "source": "structured" |
    # "heuristic"}.
    quota: dict | None = None
    # The CLI's stream explains why a normally exited turn produced no reply.
    incomplete: bool = False
    # Set by the worker for a ``session_usage`` CLI: the session's running total, while
    # ``usage`` becomes this turn's share of it (None when that isn't known).
    session_usage: dict | None = None
    # The account's usage-limit windows as the CLI reported them with this turn (see
    # Adapter.usage_limits); None when it reported none.
    limits: list[dict] | None = None
    # ``usage`` counts only the steps reported before the turn stopped without its final report.
    partial_usage: bool = False
    # What the CLI itself estimated the turn cost (#82), where it reports one (Claude Code's
    # ``total_cost_usd``; see claude_cost): {"usd": float, "basis", "provider", "key_source"}.
    # Never worked out from token prices: None for a CLI that reports no cost.
    cost: dict | None = None
    # The provider refused the model or region (a wrong model id or inference profile, a
    # region without it, no access to it; #36): retrying or repairing can't help.
    config_error: bool = False
    # agent-bus refused or stopped the turn to keep the peer isolated (PEER_SETUP: a repository
    # hook, an MCP server it couldn't switch off, a startup event it couldn't check): a fresh
    # session would be refused the same way, so the worker neither retries nor pins it (#100).
    refused: bool = False
    # False when Adapter.run returned before the CLI started (its setup was refused, or the
    # subprocess couldn't be created): nothing ran, so no session was started or used (#129).
    launched: bool = True
    # A turn on another machine (#18, ``remote.run``) that gave no acceptable result: the host
    # couldn't be reached, the pipe dropped, or what came back wasn't one well-formed result.
    # Nothing of it is used, and it is never retried in a fresh session (REMOTE_UNREACHABLE).
    unreachable: bool = False
    # The other machine withdrew its isolation evidence after the turn ran: the session this
    # machine pinned for it must not be resumed.
    discard_session: bool = False
    # What that machine's runner refused the turn with (AGENT_UNAVAILABLE, ISOLATION_UNVERIFIED,
    # BAD_REQUEST), when it did.
    remote_code: str | None = None


@dataclass
class Invocation:
    argv: list[str]
    stdin: str | None = None
    external_id: str | None = None  # known up front (claude --session-id)
    # stdin is the first message of a stream-json input, kept open for check-ins (#292).
    keep_stdin: bool = False
    # Written to stdin first; the prompt (``stdin``) is held until the parser sets
    # ``StreamState.released`` (#32, codex-5 on PR #347: Claude's startup is checked before the
    # model can be called at all).
    handshake: str | None = None
    handshake_ids: tuple = ()  # the request ids in it, each to be answered
    # Where the CLI starts, when not in the turn's directory (Antigravity's, #442).
    cwd: str | None = None


@dataclass
class CheckIns:
    """Check-ins partway through a turn (#292): at each share of its time limit (0.5 for half
    way), the turn gets ``message(share, seconds left, paused)``, ``paused`` when agent-bus
    stopped the turn for it and resumes its session with it."""
    shares: tuple[float, ...]
    message: Callable[[float, float, bool], str]


def _minutes(seconds: float) -> str:
    m = max(1, round(seconds / 60))
    return f"{m} minute{'s' if m != 1 else ''}"


class _CheckInPlan:
    """One turn's check-ins as they fall due (``tick``, from the turn's watchdog): a "steer"
    check-in is written to the CLI's stdin at once; a "resume" one is ``armed`` until the
    stream shows a tool call's end, where the reader stops the CLI (``paused``) for
    ``Adapter.run`` to resume its session with it."""

    def __init__(self, mode: str, checkins: CheckIns, start: float, end: float, line: Callable[[str], str]):
        self.mode, self.checkins, self.end, self.line = mode, checkins, end, line
        self.due = sorted((start + s * (end - start), s) for s in checkins.shares if 0 < s < 1)
        self.armed: float | None = None
        self.paused: float | None = None
        self._notes: list[str] = []
        self._lock = threading.Lock()

    def tick(self, now: float, send: Callable[[str, Callable[[bool], None]], None]) -> None:
        """Fire the check-ins due by ``now``.  ``send(line, done)`` writes a "steer" one without
        blocking the caller (the watchdog), and calls ``done(ok)`` once it is written or not."""
        while self.due and now >= self.due[0][0]:
            _, share = self.due.pop(0)
            left = self.end - now
            if left < CHECKIN_MIN_LEFT_S:
                self.due.clear()
                return
            if self.mode == "resume":
                self.armed = share  # a later share replaces one still waiting for a tool call's end
                continue

            def done(ok: bool, pct: int = round(share * 100), left: float = left) -> None:
                with self._lock:
                    self._notes.append(f"sent a check-in into the running turn at {pct}% of its time limit, "
                                       f"about {_minutes(left)} left" if ok else
                                       f"could not send the check-in at {pct}% of its time limit: the CLI's "
                                       "input is closed")
            send(self.line(self.checkins.message(share, left, False)), done)

    def drain(self) -> list[str]:
        """What happened since the last call, for the turn's events (the reader's thread posts them)."""
        with self._lock:
            out, self._notes = self._notes, []
        return out


@dataclass
class StreamState:
    text_parts: list[str] = field(default_factory=list)
    final: str | None = None
    external_id: str | None = None
    error: str | None = None
    step_text: dict = field(default_factory=dict)  # per-step text, for clients that stream deltas
    usage: dict | None = None
    step_usage: dict | None = None  # Antigravity: this run's steps' token counts, summed
    resumed: bool = False  # this run resumed an existing session
    rollout: tuple | None = None  # Codex: (rollout file, its size) before a resumed turn ran
    rate_limit: dict | None = None  # Claude's latest rate_limit_event info
    rate_limit_at: float | None = None  # when it arrived
    cost: dict | None = None  # Claude: the CLI's own cost estimate for this run (claude_cost, #82)
    key_source: str | None = None  # Claude: its system/init event's apiKeySource
    unknown: dict = field(default_factory=dict)  # event type -> count, for types the adapter doesn't know
    stray: int = 0  # non-JSON stdout lines (diagnostics), counted only
    pending: dict = field(default_factory=dict)  # step index -> tool name, for tool steps with no end state
    failed_tools: set = field(default_factory=set)  # names of tool steps that ended in an error
    tool_names: dict = field(default_factory=dict)  # tool call id -> tool name, for its tool_failed event (#161)
    denied: list = field(default_factory=list)  # actions the CLI reported denying (sanitised labels)
    api_error: str | None = None  # Claude: the last API error's own type ("model_not_found", ...)
    api_status: int | None = None  # and its HTTP status, if it gave one
    # Set by an adapter's parser when the stream shows the turn can't run safely (say, an MCP
    # server it couldn't switch off went live): the CLI is stopped at once and the turn fails.
    abort: str | None = None
    mcp_seen: bool = False  # Copilot listed the MCP servers it loaded (#32)
    unlisted: set = field(default_factory=set)  # Copilot calls of tools outside the turn's list, still open (#32)
    unlisted_names: dict = field(default_factory=dict)  # their tool names, as started
    # Set by the parser on the line where a tool call ended (#292): a "resume" check-in stops the
    # CLI there.  ``done``: the turn's result arrived (a stream-json stdin is closed then).
    boundary: bool = False
    done: bool = False
    done_at: float | None = None
    tools_running: set = field(default_factory=set)  # Codex: ids of tool items started, not yet completed
    init_checked: bool = False  # Claude: a system/init event of this run passed ``ClaudeAdapter.init_problem``
    # Set when the startup questions of an ``Invocation.handshake`` were answered as expected: the
    # prompt goes in then.  ``handshake``: the request ids still unanswered.
    released: threading.Event = field(default_factory=threading.Event)
    handshake: set = field(default_factory=set)


Emit = Callable[[str, str], None]  # (kind, text)


class Adapter:
    # The harness this adapter drives (#43).  Each turn runs one participant on it:
    # ``self.participant``, whose launch settings it uses.
    agent: str
    default_command: str
    # Bump when the invocation or what the parser relies on changes, so a version's
    # recorded evidence is tied to the recipe it was gathered with (issue #32).
    recipe: str = "1"
    # Stream event types this adapter understands.  Anything else is counted and
    # reported, never fatal on its own: CLIs add event types often.
    known_events: frozenset = frozenset()
    # What web access a headless turn gets when web search is on (issue #46), and whether
    # turning it off (peers.<agent>.web_search = false) is enforced by the CLI or only asked
    # of the model.  Searches run on the vendor's side, not from this machine.
    web_tools: str = "search and fetch pages"
    web_off_enforced: bool = True
    # The CLI's usage report is the whole session's running total, so a resumed turn's own
    # share is the difference from the session's previous report (issue #26).
    session_usage: bool = False
    # Whether the CLI reports what a run cost (#82; TurnResult.cost): a launched run of it that
    # reported none (it stopped before its result) is then recorded as such, so a total over it
    # is flagged as partial.
    reports_cost: bool = False
    # How the discussion preamble describes the web access a turn gets (issue #46).
    web_note: str = " and search the web"
    # Variables removed from the CLI's environment: ones that would widen what a headless
    # turn may do, whatever its flags say.
    drop_env: tuple[str, ...] = ()
    # The CLI's own model credentials, which ``scrubbed`` keeps on a turn that runs commands.
    model_auth_env: tuple[str, ...] = ()

    def model_auth_keep(self) -> tuple[str, ...]:
        """The variables the CLI's own model authentication reads, kept on a turn that runs
        commands (#17); the CLI keeps them from the commands it runs."""
        return self.model_auth_env
    # The headless turn can run read-only shell commands (git), so a review prompt can give
    # it commands to read the pinned head (#93).
    shell: bool = False
    # The turn can list directories or search, so a review prompt need not list the files of
    # its pinned head's snapshot (#111).
    lists_files: bool = True
    # A full snapshot of a review's head is the turn's working directory, not just an added one
    # (#249).  Only for a CLI that resumes a session by its id wherever it runs: each head has a
    # copy of its own (debriefs resume in the thread's scratch directory, see resumes_elsewhere).
    # Claude Code keeps sessions per project directory.  Copilot resumes in the directory it is
    # told with -C (live probe, 1.0.125, #225).
    snapshot_cwd: bool = False
    # The harness's file reads come back with line numbers.  Copilot's don't (#313: copilot ran
    # a separate search to cite lines), so its first pass gets prompts.SEARCH_LINES.
    numbered_reads: bool = True
    # The harness's environment summary lists only its working directory and some added ones, not
    # the review's copy of the head added with --add-dir, although reads there work (Copilot,
    # #225): its review prompts say the copy is readable (prompts.COPY_UNLISTED).
    unlisted_add_dirs: bool = False
    # A resumed session of the harness kept reading by the absolute paths of its earlier turns
    # after its working directory moved to the new head's copy (Copilot, #313): its resumed
    # follow-up says it now runs in this head's copy (prompts.FOLLOWUP_COPY_CWD).
    cwd_move_note: bool = False
    # A resumed turn's harness header lists every directory the conversation's turns ran in or
    # added, not only this turn's (#294): so a review's debrief, which needs no copy of the
    # head, resumes in the thread's scratch directory rather than adding the live checkout.
    keeps_workspaces: bool = False
    # The harness resumes a session by its id from a directory other than the one it ran in, even
    # once that one is deleted: its debriefs resume in the thread's scratch directory, never the
    # checkout, which may be gone or replaced since (#344).
    resumes_elsewhere: bool = False
    # The harness can run a review's commands confined to a disposable writable copy of its head,
    # with network to public hosts only (#17): a repo's ``peer_commands`` applies to it.
    runs_commands: bool = False
    # The harness can't confine commands itself, so agent-bus runs them (broker.py, #17, t-ea190e):
    # through a tool of the agent-bus MCP server the CLI loads, named by the turn's spec file.
    brokered: bool = False
    # A harness that otherwise runs review turns in the checkout (no ``snapshot_cwd``) runs one
    # whose commands agent-bus may run in its copy of the head, as ``snapshot_cwd`` ones do (Claude's).
    commands_in_snapshot: bool = False

    def commands_unavailable(self) -> str | None:
        """Why this participant's review turns can't run commands on this host and config, or
        None (only ``runs_commands`` harnesses are asked)."""
        return None

    def commands_path(self, dirs: list[str]) -> str | None:
        """The PATH a command turn's commands get with ``dirs`` (the repo's usable ``review_path``)
        first (#319), when the harness's own sandbox can take it safely; None: the prompt gives a
        prefix instead (#307).  A brokered harness's commands get them from the broker.  Codex's
        is set on every command turn on Linux, with or without ``dirs`` (#378)."""
        return None

    # Set by the worker on a review turn that may run commands (#17): {"copy": the writable copy,
    # the turn's working directory; "network": shell access to public hosts; "tag": the turn's
    # AGENT_BUS_PEER; "path": the commands' PATH, the repo's review_path directories first, from
    # ``commands_path``, #319}.  None: today's read-only turn.
    commands: dict | None = None
    # Set by the worker on a read-only review turn that may search its pinned head through
    # agent-bus's search_head (headsearch.py, t-29d3ba; Antigravity only): {"spec": the grant's
    # path, "work": the worker's work root, "server": (path, SHA-256) of the MCP executable the
    # launch was checked with}.  Never together with ``commands``.
    search: dict | None = None
    # Set by the worker on a turn that may open web pages through agent-bus's open_page
    # (openpage.py, #462; Antigravity only), beside either of those or alone: {"spec", "work",
    # "server"} as for ``search``.  It counts only while web search is on (``paged``).
    pages: dict | None = None
    # Whether this launch goes without open_page though it could have it: the search or commands
    # launch with it has no passing live check, and the one without has (codex-4 on PR #464).
    pageless: bool = False

    def pages_offered(self) -> bool:
        """Whether this participant's turns are offered agent-bus's open_page (#462)."""
        return False

    @property
    def paged(self) -> bool:
        """Whether this turn has agent-bus's open_page: never with web search off."""
        return bool(self.pages and self.web_search)

    # Set by the worker on a turn that runs somewhere other than the checkout it would otherwise
    # run in (a review's snapshot, #249): the command, a relative or empty PATH entry and a
    # configured relative directory still resolve from here, never from the reviewed tree.
    launch_dir: str | None = None
    # Set by the worker on a debrief (#344): where the CLI's ``--version`` probes run (the
    # thread's scratch directory), so nothing runs in a checkout found from ``launch_dir``.
    probe_dir: str | None = None
    # Starts every turn's prompt, resumed ones included: agent-bus's rules for a headless turn
    # outrank the harness's own interactive-mode instructions (#110).  agy's is longer, and
    # its adapter adds it itself.
    headless: str = HEADLESS
    # How a check-in reaches a running turn (#292, live probes in docs/mid-turn-check-ins.md):
    # "steer" writes it to the CLI's stream-json stdin, which the model sees after its next tool
    # call; "resume" stops the CLI after a tool call and resumes the session with it; None: the
    # CLI gets none (the review prompt's clock and the wrap-up turn still apply, #289).
    checkin_mode: str | None = None
    # Set by run for invocation: this turn's prompt goes in as stream-json, stdin kept open.
    stream_input: bool = False

    def holds_prompt(self) -> bool:
        """Whether every turn takes its prompt as stream-json input, held until the CLI's
        startup passes ``Invocation.handshake``."""
        return False

    def stdin_message(self, text: str) -> str:
        """``text`` as one message of the CLI's stream-json input ("steer")."""
        raise NotImplementedError

    def event_type(self, obj: dict) -> str | None:
        t = obj.get("type")
        return t if isinstance(t, str) else None

    def __init__(self, config: Config, settings: dict | None = None, participant: str | None = None,
                 repo: str | None = None, read_repos: list[str] | tuple = ()):
        self.config = config
        self.participant = participant or self.agent
        if config.harness_of(self.participant) != self.agent:
            raise ValueError(f"participant {self.participant!r} runs on {config.harness_of(self.participant)}, "
                             f"not {self.agent}")
        self.command = config.peer_command(self.participant, self.default_command)
        self.extra = config.peer_args(self.participant)
        self.settings = settings or {}  # validated {model, effort}; see Config.peer_settings
        self.repo = repo
        # Off for the participant, or for the allow-listed repo the turn runs in (#46, #54), or
        # any other repo the thread's peers may read (#118).
        self.web_search = config.web_search(self.participant, repo, read_repos)

    def launch_fingerprint(self, cwd: str | None = None) -> str | None:
        """What isolation evidence for a turn of this participant must match (#32, #43):
        the harness and its recipe, the executable identity, and the launch settings
        that change how the CLI is isolated (its args, MCP and web settings).  Two
        participants on one harness share evidence only when these all match; model and
        effort don't change isolation, so they aren't part of it.  None when the
        executable can't be found: such a launch can't be matched to any evidence."""
        import hashlib
        ident = cli_identity(self.command, cwd)
        if ident is None:
            return None
        launch = self.config.launch(self.participant)
        material = {"harness": self.agent, "recipe": self.recipe, "executable": ident[1],
                    "args": self.extra, "web_search": self.web_search,
                    "allow_mcp": bool(launch.get("allow_mcp"))}
        # Another Codex home is another config.toml (other MCP servers, profiles): only when
        # set, so a participant without one keeps the evidence it had (#66).
        if launch.get("codex_home"):
            material["codex_home"] = self.config.codex_home(self.participant)
        # Its own environment can point the CLI at another config (CLAUDE_CONFIG_DIR, ...): only
        # when set, likewise (#36).
        if self.config.peer_env(self.participant):
            material["env"] = self.config.peer_env(self.participant)
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()

    def child_env(self) -> dict[str, str]:
        """Environment variables the participant's launch settings give its CLI: its
        configured ``env`` (#36), on top of the worker's own."""
        return self.config.peer_env(self.participant)

    def cli_path(self) -> list[str]:
        """The CLI's own PATH (the worker's, or its configured ``env``'s), its absolute entries
        only: a relative or empty one would resolve in the reviewed tree.  It is the worker
        process's own, so it holds whatever that process was started with (an agent-bus build's
        wrapper directories among them, #334)."""
        env = {**os.environ, **self.child_env()}
        return [e for e in (env.get("PATH") or os.defpath).split(os.pathsep) if os.path.isabs(e)]

    def broker_path(self, launch_dir: str) -> str:
        """The PATH a command turn's CLI starts with, as ``anchored`` passes it from ``launch_dir``,
        and so a brokered turn's agent-bus server, which gives it to the sandbox (``broker.run``).
        A wrapper around the CLI or the server may still change it."""
        path = {**os.environ, **self.child_env()}.get("PATH") or os.defpath
        return os.pathsep.join(path_dirs(path, launch_dir))

    def executable(self) -> str:
        """The command a subprocess of this turn launches: a relative path to it resolved from
        ``launch_dir`` (a bare name is looked up on ``anchored``'s PATH)."""
        if self.launch_dir and os.path.sep in self.command:
            return os.path.join(self.launch_dir, self.command)
        return self.command

    def anchored(self, env: dict[str, str]) -> dict[str, str]:
        """``env`` with its relative and empty PATH entries resolved from ``launch_dir``: the
        CLI, an env shebang or a helper it runs by name never comes from the reviewed tree.  A
        review turn has no ``launch_dir`` whose path has the PATH separator (``Worker.in_snapshot``);
        a debrief may (#344), and then those entries are left out, never anchored to the turn's
        own directory."""
        if not self.launch_dir or "PATH" not in env:
            return env
        path = os.pathsep.join(path_dirs(env["PATH"], self.launch_dir))
        return {**env, "PATH": path}

    def setting_args(self) -> list[str]:
        """This CLI's flags for the configured model and effort (none: its defaults)."""
        args = []
        if self.settings.get("model"):
            args += ["--model", self.settings["model"]]
        if self.settings.get("effort"):
            args += ["--effort", self.settings["effort"]]
        return args

    def extra_args(self) -> list[str]:
        """``self.extra`` with flags overridden by explicit ``self.settings`` stripped."""
        drop = set()
        if self.settings.get("model"):
            drop.add("--model")
        if self.settings.get("effort"):
            drop.add("--effort")
        return _strip_flags(self.extra, drop) if drop else list(self.extra)

    def invocation(self, prompt: str, resume_id: str | None, cwd: str, add_dirs: list[str]) -> Invocation:
        raise NotImplementedError

    def isolation_request(self) -> dict[str, list[str]]:
        """The flags a headless turn passes to keep the CLI from writing ("write") and from
        reaching MCP servers ("mcp"), as `agent-bus doctor` shows them (#32 stage 2A).  Each
        entry is a piece of the turn's own argv; ``<name>`` stands for each server switched
        off.  What was asked for, not evidence that the CLI enforces it."""
        return {"write": [], "mcp": []}

    def parse_line(self, obj: dict, st: StreamState, emit: Emit) -> None:
        raise NotImplementedError

    def before_run(self, st: StreamState, resume_id: str | None) -> None:
        """Note anything usage_limits needs from before the CLI runs."""

    def usage_limits(self, st: StreamState) -> list[dict] | None:
        """How much of each of the account's usage-limit windows is used, as this turn's
        CLI reported it without spending a turn of its own (issue #26): a list of
        {"window", "used" (a fraction), "minutes" (the window's length, if given),
        "resets_at" (epoch, if given), "observed_at" (when the CLI took the reading, if
        it says; else now)}, or None when the CLI reports none.  Only readings from this
        turn count: an older one may be behind a newer one from another session."""
        return None

    def incomplete(self, st: StreamState) -> str | None:
        """Why a normally-exited turn without a reply stopped partway, when the stream
        itself shows it; None leaves it to the format-drift check."""
        return None

    # Provider wording for "out of usage", matched only against a turn that already failed.
    # Kept narrow on purpose: a bare 429, "overloaded", or RESOURCE_EXHAUSTED without
    # quota wording stays an ordinary error.
    quota_patterns: tuple[str, ...] = ()

    def misconfigured(self, st: StreamState, error: str) -> bool:
        """Whether a failed turn was refused because of the model or region it asked for."""
        return False

    def classify(self, st: StreamState, error: str) -> dict | None:
        """Whether a failed turn ran out of usage: structured evidence first, then text."""
        for pat in self.quota_patterns:
            if re.search(pat, error, re.IGNORECASE):
                # The raw error stays in the job's progress events, never in the block.
                return {"resets_at": _reset_from_text(error), "source": "heuristic"}
        return None

    def run(self, prompt: str, cwd: str, timeout: float, emit: Emit, resume_id: str | None = None,
            add_dirs: list[str] | None = None, cancelled: Callable[[], bool] = lambda: False,
            peer_tag: str = "1", checkins: CheckIns | None = None) -> TurnResult:
        """One turn of the CLI, stopped at ``timeout`` seconds.  ``checkins`` (#292): check-ins at
        shares of that time, as ``checkin_mode`` delivers them: sent into the running turn
        ("steer"), or the turn stopped after a tool call and its session resumed with the
        check-in ("resume"), within the same time limit.  None, or a CLI with no mode: none."""
        start = time.time()
        end = start + timeout
        mode = self.checkin_mode if checkins is not None and checkins.shares else None
        self.stream_input = mode == "steer" or self.holds_prompt()
        try:
            inv = self.invocation(prompt, resume_id, cwd, add_dirs or [])
        except PeerSetupError as e:
            return TurnResult(ok=False, error=str(e), refused=True, launched=False,
                              search_unbound=isinstance(e, SearchUnbound))
        st = StreamState(external_id=inv.external_id, resumed=bool(resume_id))
        try:
            self.before_run(st, resume_id)
        except OSError:
            pass  # only the usage-limit reading depends on it
        # Any agent-bus MCP server the peer CLI launches sees this and refuses every tool,
        # so a headless peer can't post, start jobs, or read blind proposals.
        # drop_env goes last: a participant's configured env can't put one of them back.
        merged = {**os.environ, **self.child_env()}
        if self.commands:  # a configured env can't put a credential back either (#17)
            merged = scrubbed(merged, self.model_auth_keep())
        env = self.anchored({k: v for k, v in merged.items() if k not in self.drop_env})
        env["AGENT_BUS_PEER"] = peer_tag
        env.pop(broker.SPEC_ENV, None)  # only a turn the worker grants commands names one
        env.pop(broker.WORK_ENV, None)
        env.pop(headsearch.SPEC_ENV, None)  # nor a search grant (headsearch.py)
        if self.search and not self.commands:  # for the agent-bus MCP server the CLI starts
            env[headsearch.SPEC_ENV] = self.search["spec"]
            env[headsearch.WORK_ENV] = self.search.get("work") or headsearch.work_top()
        env.pop(openpage.SPEC_ENV, None)  # nor a page grant (openpage.py)
        if self.paged:
            env[openpage.SPEC_ENV] = self.pages["spec"]
            env[openpage.WORK_ENV] = self.pages.get("work") or headsearch.work_top()
        if self.commands:
            env["GIT_TERMINAL_PROMPT"] = "0"
            if self.commands.get("spec"):  # for the agent-bus MCP server the CLI starts (broker.py)
                env[broker.SPEC_ENV] = self.commands["spec"]
                env[broker.WORK_ENV] = self.commands.get("work") or broker.work_top()
        plan = _CheckInPlan(mode, checkins, start, end, self.stdin_message) if mode else None
        first = True
        while True:
            seg = self._segment(inv, cwd, env, st, emit, end, cancelled, plan)
            if isinstance(seg, TurnResult):  # the CLI couldn't be started
                if not first:  # an earlier run of this turn did start, in this session
                    seg.launched, seg.external_id = True, st.external_id
                return seg
            first = False
            rc, timed_out, stderr_tail = seg
            if plan is None or plan.paused is None:
                break
            share, plan.paused = plan.paused, None
            left = end - time.time()
            # Shares that fell due meanwhile are covered by this check-in.
            plan.due = [d for d in plan.due if d[0] > time.time()]
            plan.armed = None
            if cancelled() or left <= 0:  # stopped for the check-in, but the turn is over anyway
                timed_out, rc = left <= 0, -signal.SIGTERM
                break
            emit("checkin", f"stopped the turn after a tool call at {round(share * 100)}% of its time limit; "
                            f"resuming its session with a check-in, about {_minutes(left)} left")
            try:
                inv = self.invocation(plan.checkins.message(share, left, True), st.external_id, cwd,
                                      add_dirs or [])
            except PeerSetupError as e:
                return TurnResult(ok=False, error=str(e), refused=True, external_id=st.external_id,
                                  search_unbound=isinstance(e, SearchUnbound))
        return self._result(st, rc, timed_out, stderr_tail, emit)

    def _segment(self, inv: Invocation, cwd: str, env: dict[str, str], st: StreamState, emit: Emit, end: float,
                 cancelled: Callable[[], bool], plan: _CheckInPlan | None) -> tuple[int, bool, list[str]] | TurnResult:
        """One run of the CLI process, until it exits, ``end`` passes, the turn is cancelled, or
        ``plan`` stops it for a check-in: (exit code, timed out, stderr's tail)."""
        argv = [self.executable(), *inv.argv[1:]] if self.launch_dir else inv.argv
        contain = (self.commands or {}).get("contain")
        unit = None
        fence: tuple[int, int] | None = None
        if contain is not None:
            # A writable turn (#17 stage 2): the CLI and everything it starts in a scope and a
            # cgroup namespace of their own, which the caller empties (writable.quiesce) once the
            # run ends, before anything reads the workspace.
            from . import writable
            try:
                unit = writable.scope_unit(str(self.commands.get("tag") or "turn"))
                fence = os.pipe()
                argv = writable.contained_command(unit, argv, fence_fd=fence[0])
                record = self.commands.get("record_scope")
                if record is not None:
                    record(unit)  # before the launch: a worker that dies mid-turn leaves it to settle
            except (BusError, ValueError) as e:
                _close_fence(fence)
                return TurnResult(ok=False, error=f"PEER_SETUP: the turn can't be contained: {e}", refused=True,
                                  launched=False)
        try:
            proc = subprocess.Popen(
                argv, cwd=inv.cwd or cwd, stdin=subprocess.PIPE if inv.stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, env=env,
                pass_fds=(fence[0],) if fence else ())
        except OSError as e:
            _close_fence((None, fence[1]) if fence else None)  # the read end: the finally's (codex-11)
            return TurnResult(ok=False, error=f"could not start {inv.argv[0]}: {e}", launched=False)
        finally:
            if fence:
                os.close(fence[0])  # the child's now (or no one's): closed here, only here
        stop_scope = (self.commands or {}).get("stop_scope")
        abandon = threading.Event()

        def end_turn() -> None:
            # The process group, and for a writable turn its whole scope (codex-1 on #375): a
            # descendant that left the group may hold the CLI's stdout open, and the read below
            # only ends at EOF.  A scope that won't empty stops the read anyway (``abandon``):
            # the caller then finds it still populated, keeps its record and captures nothing.
            _killpg(proc)
            if stop_scope is not None:
                try:
                    if not stop_scope():
                        abandon.set()
                except Exception:  # noqa: BLE001 - judged again once the run returns (contained_run)
                    abandon.set()
        if contain is not None:
            try:
                ok = contain(proc.pid, unit)
            except Exception as e:  # noqa: BLE001
                ok, why = False, repr(e)
            else:
                why = "it never got into its own scope and cgroup namespace"
            if ok:
                try:
                    os.write(fence[1], b"go\n")  # contained: the CLI may start now
                except OSError:
                    ok, why = False, "the launch fence couldn't be opened"
            _close_fence((None, fence[1]))
            if not ok:
                # Ended at once, and its scope emptied by the caller: nothing the CLI could have
                # started is left, and the turn is refused (fail closed).
                _killpg(proc)
                return TurnResult(ok=False, error=f"PEER_SETUP: the turn couldn't be contained ({why}); it was "
                                                  "ended", refused=True, external_id=st.external_id)
        spawned = (self.commands or {}).get("on_spawn")
        if spawned is not None:  # a command turn's read slot stays taken while it runs (#17, codex-1)
            try:
                spawned(proc.pid)
            except Exception as e:  # noqa: BLE001
                # Unrecorded, the slot would be free to another job if this worker died while
                # the CLI runs: end it at once (milliseconds in, it can't have run a command:
                # that takes a model response first), and fail the turn.
                _killpg(proc)
                return TurnResult(ok=False, error=f"PEER_SETUP: could not record the CLI as reading its read slot "
                                                  f"({e!r}); the turn was ended", refused=True,
                                  external_id=st.external_id)

        # Supervision starts before any I/O, so a peer that never reads stdin or never
        # writes stdout still hits the timeout and cancellation.
        timed_out = False
        killer_done = threading.Event()
        # A stream-json stdin stays open for check-ins (#292) until the turn's result.
        stdin_lock = threading.Lock()
        fed = threading.Event()

        def send(line: str, done: Callable[[bool], None]) -> None:
            # In a thread of its own: a CLI that stops reading its stdin must never hold up the
            # watchdog, which enforces the time limit.
            def write() -> None:
                ok = False
                if fed.wait(30):  # after the prompt, never in the middle of it
                    with stdin_lock:
                        try:
                            if proc.stdin is not None and not proc.stdin.closed:
                                proc.stdin.write(line)
                                proc.stdin.flush()
                                ok = True
                        except (BrokenPipeError, OSError, ValueError):
                            pass
                done(ok)
            threading.Thread(target=write, daemon=True).start()

        def watchdog() -> None:
            nonlocal timed_out
            while not killer_done.wait(0.5):
                if time.time() > end or cancelled():
                    timed_out = time.time() > end
                    end_turn()
                    return
                if self.commands and proc.poll() is not None:
                    # The CLI is gone, but a command it left in the background may hold its
                    # stdout open (and keep writing in the copy): end the group (#17), and a
                    # writable turn's scope.
                    end_turn()
                    return
                if plan is not None and not st.done and plan.paused is None:
                    plan.tick(time.time(), send)

        killer = threading.Thread(target=watchdog, daemon=True)
        killer.start()

        stderr_tail: list[str] = []

        def pump_stderr() -> None:
            assert proc.stderr
            for line in proc.stderr:
                stderr_tail.append(line)
                del stderr_tail[:-40]

        threading.Thread(target=pump_stderr, daemon=True).start()

        st.init_checked = False  # each run of the CLI shows its own startup
        st.released = threading.Event()
        st.handshake = set(inv.handshake_ids) if inv.handshake else set()

        def feed_stdin() -> None:
            assert proc.stdin
            try:
                if inv.handshake:
                    # The startup questions first; the prompt only once the parser accepts the
                    # answers (``st.released``).  A CLI that doesn't answer in time is stopped.
                    with stdin_lock:
                        proc.stdin.write(inv.handshake)
                        proc.stdin.flush()
                    deadline = min(end, time.time() + HANDSHAKE_S)
                    while not st.released.wait(0.1):
                        if st.abort or cancelled() or proc.poll() is not None:
                            return
                        if time.time() > deadline:
                            st.abort = (f"ISOLATION_UNVERIFIED: {self.participant}'s CLI didn't answer agent-bus's "
                                        "startup check in time; its prompt was never sent")
                            _killpg(proc)
                            return
                    if st.abort:
                        return
                with stdin_lock:
                    proc.stdin.write(inv.stdin or "")
                    if inv.keep_stdin:
                        proc.stdin.flush()
                    else:
                        proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                fed.set()

        if inv.stdin is not None:
            threading.Thread(target=feed_stdin, daemon=True).start()
        assert proc.stdout
        try:
            rc = self._read_stream(proc, st, emit, plan, stdin_lock if inv.keep_stdin else None,
                                   source=_lines_until(proc, abandon) if stop_scope is not None else None,
                                   abandoned=abandon if stop_scope is not None else None)
        except BaseException:
            # Nothing of the turn may outlive a failed read: the worker removes a writable copy
            # once this returns (#17).
            _killpg(proc)
            killer_done.set()
            raise
        if self.commands or (plan is not None and plan.paused is not None):
            # A command the peer started in the background may outlive the CLI: none may still
            # run (and write) once the worker removes the copy (#17).  And a turn stopped for a
            # check-in is over before its session resumes.
            _killpg(proc)
        killer_done.set()
        # A watchdog already stopping the turn finishes first: the leader can exit on SIGTERM
        # while a child that ignores it waits for the SIGKILL after the grace period, and a
        # worker that exits once this returns would take that SIGKILL with it (#120).
        killer.join()
        if plan is not None:
            for text in plan.drain():
                emit("checkin", text)
        if inv.keep_stdin and st.done_at is not None and st.done_at <= end:
            # Its result came in time: the watchdog may still have stopped the CLI after it.
            timed_out = False
        return rc, timed_out, stderr_tail

    def _read_stream(self, proc: subprocess.Popen, st: StreamState, emit: Emit, plan: _CheckInPlan | None = None,
                     stdin_lock: threading.Lock | None = None, source=None,
                     abandoned: threading.Event | None = None) -> int:
        """Parse the CLI's stdout until it ends (or the stream aborts the turn, or ``plan`` stops
        it for a check-in); its exit code.  ``source``: its lines, when not read from
        ``proc.stdout`` directly (a writable turn's, ``_lines_until``).  ``abandoned``: once set,
        the CLI isn't waited for either (codex-1 on #375: its scope wouldn't empty, so the CLI
        itself may never exit); the exit code is then SIGKILL's."""
        for line in (proc.stdout if source is None else source):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                # Unstructured stdout is diagnostics, never the reply (issue #32).
                st.stray += 1  # counted only: a wrapper's output may hold secrets
                continue
            if isinstance(obj, dict):
                typ = self.event_type(obj)
                if typ not in self.known_events:
                    key = (typ or "(none)")[:40]
                    st.unknown[key] = st.unknown.get(key, 0) + 1
                st.boundary = False
                try:
                    self.parse_line(obj, st, emit)
                except Exception as e:  # never let a format change kill the worker
                    emit("error", f"unparsed event: {e}")
                if st.abort:
                    # Stop the whole process group, even when its leader has already exited (a
                    # child may still run), and stop reading: what the CLI buffered before the
                    # kill isn't parsed (#100).
                    st.error = st.error or st.abort
                    _killpg(proc)
                    break
                if plan is not None:
                    for text in plan.drain():
                        emit("checkin", text)
                if stdin_lock is not None and st.done:
                    # The turn's result (#292): no more input.  A check-in sent too late for this
                    # turn would start a turn of its own once stdin ends, so the CLI gets a few
                    # seconds to exit, and is stopped if it doesn't; whatever it writes after
                    # its result isn't this turn's.
                    held = stdin_lock.acquire(timeout=2)  # a check-in being written finishes first
                    try:
                        proc.stdin.close()
                    except (BrokenPipeError, OSError, ValueError):
                        pass
                    finally:
                        if held:
                            stdin_lock.release()
                    try:
                        proc.wait(STDIN_GRACE_S)
                    except subprocess.TimeoutExpired:
                        _killpg(proc)
                        proc.wait()
                    # The result decides the turn (its own error is in st.error), never how the
                    # process ended after it: a late check-in's turn may exit non-zero.
                    return 0
                if plan is not None and plan.armed is not None and st.boundary and st.external_id:
                    if plan.end - time.time() < CHECKIN_MIN_LEFT_S:
                        plan.armed = None  # too late now to be worth a restart: the turn goes on
                        continue
                    # A tool call just ended: stop here, between tool calls, for the check-in.
                    plan.paused, plan.armed = plan.armed, None
                    _killpg(proc)
                    proc.wait()
                    return 0
        if abandoned is not None:
            while (rc := proc.poll()) is None:
                if abandoned.wait(0.1):
                    return -signal.SIGKILL
            return rc
        return proc.wait()

    def end_check(self, st: StreamState) -> None:
        """Once the stream has ended, however it ended: set ``st.abort`` when what it showed rules
        the turn out (Copilot's, #32).  Nothing by default."""

    def _result(self, st: StreamState, rc: int, timed_out: bool, stderr_tail: list[str], emit: Emit) -> TurnResult:
        """The turn's result, from what its stream and exit showed."""
        if not isinstance(st.external_id, str) or not st.external_id.strip():
            st.external_id = None  # only a non-empty string can be pinned and resumed
        if not isinstance(st.final, str):
            st.final = None
        st.text_parts = [p for p in st.text_parts if isinstance(p, str)]
        if st.stray:
            emit("format", f"{st.stray} non-JSON stdout line(s) from {self.participant} (not shown)")
        if st.unknown:
            emit("format", f"unrecognised {self.participant} stream events: "
                 + ", ".join(f"{k}×{n}" for k, n in sorted(st.unknown.items())[:10]))
        text = st.final if st.final is not None else "".join(st.text_parts)
        # Steps that finished before a turn failed, timed out or ended without its result
        # still used their tokens: kept, marked as a partial count.
        partial = st.usage is None and st.step_usage is not None
        st.usage = st.usage or st.step_usage
        try:
            limits = self.usage_limits(st)
        except Exception as e:  # noqa: BLE001 - the windows are a hint; never fail a turn on them
            emit("format", f"could not read {self.participant}'s usage limits: {e!r}"[:300])
            limits = None
        if not st.abort:
            self.end_check(st)
        # The refusal first: the deadline can pass while _killpg waits on an aborted turn, and a
        # timeout would let the worker retry it or pin the aborted attempt's session (#120).
        if st.abort:
            return TurnResult(cost=st.cost, ok=False, text="", external_id=st.external_id, error=st.abort, usage=st.usage,
                              partial_usage=partial, limits=limits, refused=True)
        if timed_out:
            return TurnResult(cost=st.cost, ok=False, text=text, external_id=st.external_id, error="turn timed out",
                              timed_out=True, usage=st.usage, partial_usage=partial, limits=limits)
        if rc != 0 or st.error:
            err = st.error or f"exit {rc}: {''.join(stderr_tail)[-800:]}"
            # err already ends with the stderr tail unless the stream reported its own error.
            full = err + "\n" + "".join(stderr_tail)[-800:] if st.error else err
            try:
                quota = self.classify(st, full)
            except Exception:  # noqa: BLE001 - classification is best-effort
                quota = None
            try:
                config_error = not quota and self.misconfigured(st, full)
            except Exception:  # noqa: BLE001
                config_error = False
            return TurnResult(cost=st.cost, ok=False, text=text, external_id=st.external_id, error=err, usage=st.usage,
                              partial_usage=partial, limits=limits, quota=quota, config_error=config_error)
        # Exited normally: the reply and a session id to resume are both required.
        missing = [what for what, ok in (("a reply", text.strip()), ("a session id", st.external_id)) if not ok]
        # Only the reply missing: the stream itself may show why the turn stopped early.  A
        # missing session id, or a stopped turn nothing explains, stays drift.
        why = self.incomplete(st) if missing == ["a reply"] else None
        if why:
            # No reply text at all: a whitespace-only response must not reach JSON repair.
            return TurnResult(cost=st.cost, ok=False, text="", external_id=st.external_id, usage=st.usage,
                              partial_usage=partial, limits=limits, incomplete=True, error=f"PEER_TURN_INCOMPLETE: {self.participant} {why}")
        if missing:
            return TurnResult(cost=st.cost, ok=False, text=text, external_id=st.external_id, usage=st.usage,
                              partial_usage=partial, limits=limits, format_changed=True, error=f"PEER_FORMAT_CHANGED: {self.participant} exited normally without "
                                    + " or ".join(missing))
        return TurnResult(cost=st.cost, ok=True, text=text, external_id=st.external_id, usage=st.usage, partial_usage=partial, limits=limits)


def path_dirs(path: str, base: str) -> list[str]:
    """A PATH's directories as a launch from ``base`` searches them (``cli_identity`` and
    ``Adapter.anchored`` alike, codex-7 on #345): a relative or empty entry resolved against
    ``base``, unless ``base`` has the PATH separator in it, which a PATH can't hold: such entries
    are then left out (a debrief's CLI found from such a checkout, #344).  Never empty, which
    would search the working directory: the system default then."""
    entries = path.split(os.pathsep)
    if os.pathsep in base:
        dirs = [e for e in entries if os.path.isabs(e)]
    else:
        dirs = [e if os.path.isabs(e) else os.path.join(base, e or ".") for e in entries]
    return dirs or os.defpath.split(os.pathsep)


def cli_identity(command: str, cwd: str | None = None) -> tuple[str, str] | None:
    """(path to launch, identity) of the CLI a turn in ``cwd`` would run.  The identity
    is the resolved real path plus its device, inode, size, mtime and ctime, so a rebuilt,
    upgraded or replaced binary is a new identity, even one put in place with its old size and
    timestamps (#32, codex-4 on #331: a rename or write changes the inode or ctime).  A
    relative command, or a relative PATH entry, is resolved against ``cwd`` as the
    turn's own launch would.  None if it can't be found."""
    base = cwd or os.getcwd()
    if os.path.sep in command:
        found = command if os.path.isabs(command) else os.path.join(base, command)
        found = found if os.access(found, os.X_OK) else None
    else:
        found = shutil.which(command, path=os.pathsep.join(path_dirs(os.environ.get("PATH", os.defpath), base)))
    if not found:
        return None
    # Fingerprint the resolved binary, but keep the path the turn would launch: a
    # wrapper may dispatch on its own name or find files relative to it.
    real = os.path.realpath(found)
    try:
        st = os.stat(real)
    except OSError:
        return None
    # Both paths are in the identity: aliases of one binary that dispatch on their
    # name are probed separately.
    return found, f"{found}->{real}:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


# A `--version` probe that runs longer than this is abandoned as "unknown" ...
VERSION_PROBE_TIMEOUT_S = 10
# ... and the same binary identity reports "unknown" without probing for this long
# before one caller tries again (#41: a slow cold start must not stick forever).
VERSION_TIMEOUT_COOLDOWN_S = 60


def cli_version(bus, agent: str, command: str, cwd: str | None = None, run_in: str | None = None) -> str:
    """The CLI's own ``--version`` line, probed once per binary identity and cached in
    the bus (issue #32).  ``cwd`` resolves a relative command or PATH entry; the probe runs
    there, or in ``run_in`` (a debrief's scratch directory, never its checkout, #344).  "unknown" when it can't be found or doesn't say.  A miss is
    probed under a per-binary file lock, so concurrent jobs share one probe and its
    answer.  A probe that times out isn't cached: the identity answers "unknown" at
    once for a cooldown, then the next caller probes again (issue #41)."""
    ident = cli_identity(command, cwd)
    if ident is None:
        return "unknown"
    launch, key = ident

    def settled() -> str | None:
        cached = bus.cli_version(key)
        if cached is not None:
            return cached
        retry_after = bus.cli_version_retry_after(key)
        return "unknown" if retry_after is not None and time.time() < retry_after else None

    found = settled()
    if found is not None:
        return found
    import fcntl
    import hashlib
    lock_dir = Path(bus.path).parent / "locks"  # next to the cache itself
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock = lock_dir / f"version-{hashlib.sha256(key.encode()).hexdigest()[:16]}.lock"
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        # Another caller may have probed, or timed out, while we waited for the lock.
        found = settled()
        if found is not None:
            return found
        version = probe_version(launch, run_in or cwd)
        if version is None:
            bus.set_cli_version_timeout(key, agent, launch, time.time() + VERSION_TIMEOUT_COOLDOWN_S)
            return "unknown"
        bus.set_cli_version(key, agent, launch, version)
        return version


def probe_version(launch: str, cwd: str | None = None) -> str | None:
    """Run ``launch --version`` once: its first non-empty line, "unknown" when it fails or
    says nothing, None when it timed out.  Nothing is cached here."""
    version = "unknown"
    try:
        # errors="replace": a stray undecodable byte (say, a wrapper's diagnostic on
        # stderr) must not stop the turn this probe runs ahead of.  Its own session, so
        # a timeout kills the whole group: a grandchild still holding the pipes (a shim
        # launching the real binary) can't keep this probe, and the lock, waiting (#52).
        proc = subprocess.Popen([launch, "--version"], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors="replace", stdin=subprocess.DEVNULL, start_new_session=True,
                                env={**os.environ, "AGENT_BUS_PEER": "version-probe"})
    except OSError:
        return version
    with proc:
        try:
            stdout, stderr = proc.communicate(timeout=VERSION_PROBE_TIMEOUT_S)
        except BaseException as e:  # a timeout, a pipe error, or an interrupt
            # SIGKILL straight away: the wrapper may already be gone, so waiting on
            # it (as _killpg does) wouldn't escalate for a descendant ignoring SIGTERM.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):  # gone, or only zombies (#431)
                pass
            if not isinstance(e, (subprocess.TimeoutExpired, OSError)):
                raise
            if isinstance(e, subprocess.TimeoutExpired):
                return None
            stdout = stderr = ""
    text = stdout if (stdout or "").strip() else stderr
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    if proc.returncode == 0 and line:
        version = "".join(ch for ch in line if ch.isprintable())[:80]
    return version


# How long _killpg gives a stopped turn's process group to exit after SIGTERM.
KILL_GRACE_S = 5.0


def _close_fence(fence: tuple[int | None, int | None] | None) -> None:
    for fd in fence or ():
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _lines_until(proc: subprocess.Popen, abandon: threading.Event):
    """The lines of ``proc``'s stdout, read from its descriptor so that the read can stop without
    an EOF: once ``abandon`` is set (a writable turn whose scope wouldn't empty, codex-1 on #375,
    where whatever is left may hold the pipe open for good)."""
    import codecs
    import select
    fd = proc.stdout.fileno()
    dec = codecs.getincrementaldecoder("utf-8")("replace")
    buf = ""
    while not abandon.is_set():
        ready, _, _ = select.select([fd], [], [], 0.2)
        if not ready:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            buf += dec.decode(b"", final=True)
            if buf:
                yield buf
            return
        buf += dec.decode(chunk)
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            yield line + "\n"


def _killpg(proc: subprocess.Popen) -> None:
    """SIGTERM the turn's whole process group, then SIGKILL whatever of it is left after the
    grace period, even when the leader exited at once: a descendant that ignores SIGTERM
    would otherwise outlive it (#120).  The group id stays reserved while any member lives,
    so the SIGKILL can't reach an unrelated group."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return  # the group is already gone
    except PermissionError:
        # macOS answers EPERM when no member it found could take the signal, as when the
        # group's only members left are zombies (#431).  Poll and escalate as usual: they're
        # reaped soon, and the SIGKILL below still reaches a member that could not be signalled.
        pass
    end = time.monotonic() + KILL_GRACE_S
    try:
        proc.wait(KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    # The leader is reaped (or still running): poll the rest of the group until it's empty.
    while time.monotonic() < end:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass  # only zombies left, on macOS (#431): poll until they're reaped
        except OSError:
            break
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


_UNITS = {}
for _names, _secs in ((("d", "day", "days"), 86400), (("h", "hr", "hrs", "hour", "hours"), 3600),
                      (("m", "min", "mins", "minute", "minutes"), 60), (("s", "sec", "secs", "second", "seconds"), 1),
                      (("ms", "millisecond", "milliseconds"), 0.001)):
    _UNITS.update(dict.fromkeys(_names, _secs))


def _reset_from_text(text: str, now: float | None = None) -> float | None:
    """A reset time the error text states unambiguously: a Unix timestamp after a
    pipe (Claude's "usage limit reached|1736280000") or a relative "try again in 2 hours,
    and 5 minutes".  Wall-clock times like "at 3:05 PM" have no date or zone: not trusted.
    An unknown unit makes the whole duration untrusted."""
    now = time.time() if now is None else now
    m = re.search(r"\|\s*(\d{10})\b", text)
    if m:
        return float(m.group(1))
    term = r"\d+\s*[a-z]+"
    m = re.search(rf"(?:try again|resets?|available again) in ({term}(?:\s*(?:,\s*and|,|and)?\s*{term})*)",
                  text, re.IGNORECASE)
    if m:
        total = 0.0
        for n, unit in re.findall(r"(\d+)\s*([a-z]+)", m.group(1), re.IGNORECASE):
            if unit.lower() == "and":
                continue
            secs = _UNITS.get(unit.lower())
            if secs is None:
                return None
            total += int(n) * secs
        return now + total if total else None
    return None


def _num(v: object) -> int | None:
    return v if type(v) is int and v >= 0 else None


def usage_from(raw: object, keys: dict[str, str]) -> dict | None:
    """Token counters renamed to agent-bus's names ({ours: theirs}); absent ones skipped."""
    if not isinstance(raw, dict):
        return None
    out = {ours: _num(raw.get(theirs)) for ours, theirs in keys.items()}
    out = {k: v for k, v in out.items() if v is not None}
    return out or None


def claude_cost(result: dict, key_source: str | None = None) -> dict | None:
    """Claude Code's own estimate of what a run cost (#82): its result event's
    ``total_cost_usd`` (the whole process's, so every check-in sent into the run is in it), with
    how it priced it (``modelUsage[*].costBasis``, "list" so far: list prices, whatever the
    account is billed), the provider (``modelUsage[*].provider``: "firstParty", "bedrock") and the
    run's ``apiKeySource`` ("none" for a claude.ai sign-in, whose subscription isn't billed per
    token).  None unless the cost is a finite non-negative number.  Live: Claude Code 2.1.330 and
    2.1.345."""
    usd = result.get("total_cost_usd")
    if type(usd) not in (int, float) or not math.isfinite(usd) or usd < 0:
        return None
    models = [m for m in (result.get("modelUsage") or {}).values() if isinstance(m, dict)] \
        if isinstance(result.get("modelUsage"), dict) else []

    def one(key: str) -> str | None:
        found = {_safe_name(m[key]) for m in models if isinstance(m.get(key), str)}
        return found.pop() if len(found) == 1 else "mixed" if found else None
    return {"usd": float(usd), "basis": one("costBasis"), "provider": one("provider"), "key_source": key_source}


def format_cost(cost: dict | None) -> str:
    """`` · est. cost $0.1267 (the CLI's estimate)``, or "" for a turn whose CLI reported none."""
    if not cost:
        return ""
    return f" · est. cost ${cost['usd']:.4f} (the CLI's estimate)"


def uncached_input(u: dict) -> int | None:
    """Input tokens not read from a cache: fresh input plus input written to the cache
    (#101).  Every adapter's "input" is the fresh part (CodexAdapter takes the cached part
    out of codex's own count), so this is the same sum for every CLI."""
    if "input" not in u and "cache_write" not in u:
        return None
    return u.get("input", 0) + u.get("cache_write", 0)


def format_usage(u: dict | None, label: str = "tokens") -> str:
    """`` · tokens in 26470 (9333 cached, 17137 uncached) out 4 thinking 0``: input split into
    what came from the CLI's prompt cache and what didn't (#101)."""
    if not u:
        return ""
    parts = []
    fresh = uncached_input(u)
    if fresh is not None or "cache_read" in u:
        split = [f"{u['cache_read']} cached"] if "cache_read" in u else []
        split += [f"{fresh} uncached"] if fresh is not None else []
        parts.append(f"in {(fresh or 0) + u.get('cache_read', 0)} ({', '.join(split)})")
    parts += [f"{name} {u[k]}" for k, name in (("output", "out"), ("thinking", "thinking")) if k in u]
    return f" · {label} " + " ".join(parts)


def _limit(window: object, used: object, minutes: object = None, resets_at: object = None) -> dict | None:
    """One usage-limit window, checked: a short name, a finite fraction used, and the
    optional length and reset time when they're well formed."""
    if not isinstance(window, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", window):
        return None
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 10:
        return None  # also rejects nan
    ok = lambda v: not isinstance(v, bool) and isinstance(v, (int, float)) and 0 < v < 1e11  # noqa: E731
    return {"window": window, "used": float(used), "minutes": int(minutes) if ok(minutes) else None,
            "resets_at": float(resets_at) if ok(resets_at) else None}


def codex_rollout(thread_id: str, home: Path | None = None) -> Path | None:
    """The rollout file Codex keeps for a session, $CODEX_HOME/sessions/Y/M/D/rollout-…-<id>.jsonl
    (codex 0.171.0; a resumed session appends to the file of the day it started)."""
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", thread_id or ""):
        return None
    home = home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    found = sorted((home / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    return found[-1] if found else None


def _iso_time(v: object) -> float | None:
    """Epoch seconds from an ISO 8601 UTC time like codex's "2026-11-23T04:48:28.191Z"."""
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _codex_account_wide(rl: dict) -> bool:
    """Whether a Codex rate_limits snapshot is the account's own, not one model's or another
    separate allowance's (#485): those have a limit_id or limit_name other than "codex"
    (codex-rs protocol, RateLimitSnapshot).  Older versions wrote neither."""
    return all(str(rl.get(k) or "").strip().lower() in ("", "codex") for k in ("limit_id", "limit_name"))


def codex_rate_limits(path: Path, offset: int = 0) -> tuple[dict, float] | None:
    """(rate_limits, when) of the last token_count event about the whole account in a Codex
    rollout file, among the records written after byte ``offset`` (the file's size before this
    turn ran)."""
    found = None
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            if b'"token_count"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue  # e.g. a record still being written
            payload = obj.get("payload") if isinstance(obj, dict) else None
            rl = payload.get("rate_limits") if isinstance(payload, dict) else None
            # One with no window at all says nothing: keep an earlier reading of this turn.
            if isinstance(payload, dict) and payload.get("type") == "token_count" and isinstance(rl, dict) \
                    and any(isinstance(rl.get(k), dict) for k in ("primary", "secondary")) \
                    and _codex_account_wide(rl):
                t = _iso_time(obj.get("timestamp"))
                found = (payload["rate_limits"], t if t is not None else time.time())
    return found


def _short(text: str, n: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


# A peer's one-line progress note (#289): a line of its own that starts "Progress:", in the
# assistant's own streamed text (not its reasoning), maybe behind list or emphasis markup.
_PROGRESS_LINE = re.compile(r"^[ \t>*_`-]*progress\s*:[*_`]*[ \t]*(\S.*)$", re.IGNORECASE | re.MULTILINE)
PROGRESS_NOTE_MAX = 200


def progress_notes(text: str) -> list[str]:
    """The "Progress:" notes in ``text``, each one line of printable text, at most
    PROGRESS_NOTE_MAX characters."""
    out = []
    for m in _PROGRESS_LINE.finditer(text):
        note = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", m.group(1)).strip().strip("*_`").strip()
        if note:
            out.append(_short(note, PROGRESS_NOTE_MAX))
    return out


def emit_text(emit: Emit, text: str) -> None:
    """A text event for the assistant's own words, then a progress_note event per progress note
    in them (#289), cut from the whole text before the text event is shortened."""
    emit("text", _short(text))
    for note in progress_notes(text):
        emit("progress_note", note)


def _tool_text(content) -> str:
    """A Claude tool_result's content as text: a string, or its text blocks joined."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _drop_codex_feature(args: list[str], feature: str) -> list[str]:
    """Remove ``--enable <feature>`` / ``--enable=<feature>`` from a codex argv slice."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i:])
            break
        if a in ("-c", "--config"):  # its value is a value, whatever it looks like
            out.extend(args[i : i + 2])
            i += 2
            continue
        if a == "--enable" and i + 1 < len(args) and args[i + 1] == feature:
            i += 2
            continue
        if a == f"--enable={feature}":
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def _codex_overrides(args: list[str]) -> list[str]:
    """The values of every ``-c``/``--config`` override in a codex argv slice.  A separate
    value is consumed with its flag, so one like ``--`` or ``-cx=1`` is never read as a flag."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            break
        if a in ("-c", "--config"):
            if i + 1 < len(args):
                out.append(args[i + 1])
            i += 2
            continue
        if a.startswith("--config="):
            out.append(a.split("=", 1)[1])
        elif a.startswith("-c") and len(a) > 2 and not a.startswith("--"):
            out.append(a[3:] if a.startswith("-c=") else a[2:])
        i += 1
    return out


def _codex_options_end(args: list[str]) -> int:
    """Where a codex argv slice's options end: its first ``--`` that isn't a ``-c`` value."""
    i = 0
    while i < len(args):
        if args[i] == "--":
            return i
        i += 2 if args[i] in ("-c", "--config") else 1
    return len(args)


def _drop_bool_flags(args: list[str], flags: set[str]) -> list[str]:
    """Remove valueless ``flags`` from an argv slice, up to a ``--``.  A ``-c``/``--config``
    value is skipped with its flag, so it is never mistaken for one."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i:])
            break
        if a in ("-c", "--config"):
            out.extend(args[i : i + 2])
            i += 2
            continue
        if a not in flags:
            out.append(a)
        i += 1
    return out


def _codex_split_profile(args: list[str]) -> tuple[list[str], list[str]]:
    """(``--profile`` args, everything else) from a codex argv slice: a profile is a
    top-level option that ``exec resume`` doesn't accept."""
    profile: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            rest.extend(args[i:])
            break
        if a in ("-c", "--config"):
            rest.extend(args[i : i + 2])
            i += 2
            continue
        if a in ("-p", "--profile") and i + 1 < len(args):
            profile, i = ["--profile", args[i + 1]], i + 2
            continue
        if a.startswith("--profile=") or (a.startswith("-p") and len(a) > 2 and not a.startswith("--")):
            val = a.split("=", 1)[1] if a.startswith("--profile=") or a.startswith("-p=") else a[2:]
            profile, i = ["--profile", val], i + 1
            continue
        rest.append(a)
        i += 1
    return profile, rest  # the last profile given wins, as in codex


def _codex_config_args(args: list[str]) -> list[str]:
    """The config overrides and profile in a codex argv slice, as ``-c``/``--profile`` args."""
    return _codex_split_profile(args)[0] + [x for o in _codex_overrides(args) for x in ("-c", o)]


def _codex_value(override: str) -> object:
    """An override's value as codex 0.171.0 reads it (utils/cli config_override.rs): trimmed,
    then TOML (comments and all), else the text with surrounding quote characters stripped."""
    import tomllib
    raw = override.split("=", 1)[1].strip()
    try:
        return tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        return raw.strip("\"'")


def _config_key(override: str) -> str:
    return override.split("=", 1)[0].strip() if "=" in override else ""


def _key_in(key: str, keys: set[str]) -> bool:
    """``key`` is one of ``keys``, or inside a table named by one ending in a dot."""
    return key in keys or any(k.endswith(".") and key.startswith(k) for k in keys)


def _strip_flags(args: list[str], flags: set[str], config_keys: set[str] = frozenset()) -> list[str]:
    """Remove options in ``flags`` (``--flag val``, ``--flag=val``, short ``-xval``)
    and ``-c``/``--config`` overrides for ``config_keys`` from an argv slice."""
    short = {f for f in flags if len(f) == 2 and f.startswith("-") and f[1] != "-"}
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i:])
            break
        if a in flags:
            i += 2
            continue
        if any(a.startswith(f + "=") for f in flags):
            i += 1
            continue
        if any(a.startswith(f) and len(a) > 2 for f in short):
            i += 1
            continue
        if config_keys:
            if a in ("-c", "--config"):
                if i + 1 < len(args) and _key_in(_config_key(args[i + 1]), config_keys):
                    i += 2
                    continue
                out.extend(args[i : i + 2])
                i += 2
                continue
            if a.startswith("--config=") and _key_in(_config_key(a.split("=", 1)[1]), config_keys):
                i += 1
                continue
            if a.startswith("-c") and len(a) > 2 and not a.startswith("--"):
                rest = a[3:] if a.startswith("-c=") else a[2:]
                if _key_in(_config_key(rest), config_keys):
                    i += 1
                    continue
        out.append(a)
        i += 1
    return out


# statvfs's "mounted noexec" flag, which Python has a name for only on Linux.  Elsewhere it is
# Linux's value: macOS's statvfs reports only read-only and nosuid (1 and 2), so the bit is never
# set there, where no bwrap (a Linux ELF binary) is found to copy anyway.
ST_NOEXEC = getattr(os, "ST_NOEXEC", 8)

# Credentials a turn that runs commands must not hand to them (#17): with a shell and network a
# peer holding one could act as the user (push, comment, call a cloud API).  Removed from the
# CLI's own environment, before the participant's configured ``env`` goes on top; any other
# name that looks like a secret goes too, except the CLI's own model credentials.
COMMAND_ENV_DROP = frozenset({
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_CONFIG_DIR",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GOOGLE_APPLICATION_CREDENTIALS", "KUBECONFIG", "NETRC",
    "DOCKER_CONFIG", "DOCKER_AUTH_CONFIG", "NPM_CONFIG_USERCONFIG", "VAULT_ADDR"})
COMMAND_ENV_PREFIXES = ("AWS_", "AZURE_", "ARM_", "CLOUDSDK_", "GCLOUD_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_",
                        "OP_", "VAULT_")


def scrubbed(env, keep: tuple[str, ...] = ()) -> dict[str, str]:
    """``env`` without the credentials a turn that runs commands must not see (#17)."""
    def secret(name: str) -> bool:
        up = name.upper()
        return (up in COMMAND_ENV_DROP or up.startswith(COMMAND_ENV_PREFIXES) or up in cfg._SECRET_NAMES
                or bool(cfg._SECRET_NAME.search(name)))
    return {k: v for k, v in env.items() if k in keep or not secret(k)}


def bwrap_guard(bwrap: str) -> str | None:
    """A directory holding only ``bwrap``, a copy of the file ``bwrap`` (#319; the one
    ``launcher.find`` picks, never one found on PATH, #378): put first on
    a codex command turn's PATH, it pins the sandbox launcher codex looks up there before
    confinement.  A copy, not a link (codex-5 of #320): it stays whatever happens to the original
    during a turn (a Nix garbage collection, a package update), so codex's lookup never goes on
    down the PATH to the review directories.  In agent-bus's work root, which the turn's commands
    can't read or write (``credential_paths``), named for the copy's content, published whole by a
    rename and never changed or removed after (codex-2 of #320: a turn may be using it; the sweep
    leaves names starting with "." alone); if one was tampered with, a new one beside it.
    None: no such file; one that isn't an ELF executable (codex-1 of #320: a script's
    interpreter, or a helper it runs by name, would be looked up on the review directories,
    unconfined); one whose setuid, setgid or file capabilities a copy would lose; or no
    directory could be made, the copy can't be run there (a noexec mount), or its location has
    the PATH separator or a control character."""
    try:
        with open(os.path.realpath(bwrap), "rb") as f:
            st = os.fstat(f.fileno())
            data = f.read()
        if st.st_mode & (stat.S_ISUID | stat.S_ISGID) or _has_caps(f.name):
            return None
    except OSError:
        return None
    if not data.startswith(b"\x7fELF"):
        return None
    digest = hashlib.sha256(data).hexdigest()
    top = snapshot.work_root() / ".launchers"
    d = top / digest[:32]

    def pinned(g: Path) -> bool:
        try:
            b = g / "bwrap"
            if g.is_symlink() or not g.is_dir() or os.listdir(g) != ["bwrap"] or b.is_symlink():
                return False
            st = b.stat()
            # Executable where it is (codex-7 of #320): codex's lookup skips one it can't run (a
            # noexec mount) and goes on down the PATH.
            return (stat.S_ISREG(st.st_mode) and st.st_mode & 0o7777 == 0o500
                    and os.access(b, os.X_OK) and not os.statvfs(b).f_flag & ST_NOEXEC
                    and hashlib.sha256(b.read_bytes()).hexdigest() == digest)
        except OSError:
            return False

    def usable(g: Path) -> str | None:
        name = str(g)
        if os.pathsep in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            return None
        return name

    if pinned(d):
        return usable(d)
    try:
        top.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = Path(tempfile.mkdtemp(dir=top, prefix=f"{d.name}-"))
        fd = os.open(tmp / "bwrap", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o500)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o500)  # nothing added or removed in it after
    except OSError:
        return None
    try:
        os.rename(tmp, d)  # only where nothing is, or an empty directory: never a published one
    except OSError:
        if pinned(d):  # another worker's, published meanwhile
            snapshot.remove(tmp)
            return usable(d)
        return usable(tmp) if pinned(tmp) else None  # d was tampered with: this one, left as it is
    return usable(d) if pinned(d) else None


def _has_caps(path: str) -> bool:
    """Whether ``path`` has file capabilities (``security.capability``), which a copy loses."""
    try:
        return bool(os.getxattr(path, "security.capability"))
    except (OSError, AttributeError):
        return False


def participant_envs(config: Config) -> tuple[dict[str, str], ...]:
    """Every configured participant's environment as its turns get it (its ``env`` and
    ``codex_home``): the masks of a turn that runs commands cover each one's credential
    stores (``CodexAdapter.other_envs``), and a review_path inside one is left out (#307)."""
    out = []
    for name in config.participant_map():
        try:
            e = {**os.environ, **config.peer_env(name)}
            home = config.codex_home(name)
        except (KeyError, ValueError):
            continue
        if home:
            e["CODEX_HOME"] = home
        out.append(e)
    return tuple(out)


def credential_paths(env: dict[str, str] | None = None, extra: tuple[str, ...] = (),
                     also: tuple[dict[str, str], ...] = ()) -> list[str]:
    """Paths a turn's commands may not read (#17): the user's credential stores (at their default
    places under each home the turn may use, under ``XDG_CONFIG_HOME``, and wherever ``env``, the
    worker's own environment or any of ``also`` (other participants' environments) points a
    tool, e.g. ``GH_CONFIG_DIR``, ``CARGO_HOME`` or ``XDG_DATA_HOME``), the agent CLIs' homes
    (their auth), the shells' startup files (#17: one could export a credential), also where
    ``ZDOTDIR``, ``BASH_ENV`` and ``ENV`` put them, and agent-bus's config, state (its database,
    every thread's snapshots) and writable copies (another turn's).  A symlink's target, and a
    path's real location, too.  Only the outermost of nested paths: codex can't mask a path
    inside one it already masked (codex 0.173.0: bwrap "Can't create file")."""
    envs = [dict(os.environ if env is None else env), dict(os.environ), *map(dict, also)]
    paths = [p for e in envs for p in _env_credential_paths(e)]
    paths += _linked_targets(paths)
    db = cfg.db_path()
    paths += [str(cfg.state_dir()), str(cfg.config_path()), str(db), f"{db}-wal", f"{db}-shm", f"{db}-journal",
              str(cfg.state_dir().with_name(cfg.state_dir().name + "-work")), *writable_root_mask(), *extra]
    # Each by its real location only: `a/link/..` isn't `a` when `link` is a symlink, and bwrap
    # can't mask a symlink itself ("Can't mount on symlink destination", codex 0.173.0, e.g. a
    # Home Manager ~/.bash_profile), while masking its target makes it unreadable too.
    paths = list(dict.fromkeys(os.path.realpath(p) for p in paths))
    return [p for p in paths if not any(q != p and _within_path(p, q) for q in paths)]


def writable_root_mask() -> list[str]:
    """The configured ``writable_root`` (#17 stage 2): every change workspace is under it, and no
    command turn may read another thread's (a writable turn is granted its own workspace inside
    it).  Read from the config as it is now; a config that can't be loaded fails the turn rather
    than leaving the root readable."""
    root = cfg.Config.load().writable_root
    return ([root] if root else []) + recorded_workspaces()


def recorded_workspaces() -> list[str]:
    """The thread directories of every recorded change workspace (#17 stage 2), wherever the
    writable root was when each was made: one made under an earlier root stays masked until it is
    removed (codex-4 on #375).  Read from the database read-only; one that exists but can't be
    read fails the turn (PeerSetupError) rather than leaving a workspace readable."""
    import sqlite3
    db = cfg.db_path()
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            return [r[0] for r in conn.execute("SELECT tdir FROM workspaces")]
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise PeerSetupError(f"PEER_SETUP: agent-bus's database can't be read to mask change workspaces: {e}") from None


def _linked_targets(paths: list[str], depth: int = 3, limit: int = 2000) -> list[str]:
    """The targets of symlinks inside the credential directories (a ``~/.aws/credentials`` or
    ``~/.ssh/id_ed25519`` linked from elsewhere): masking the directory leaves a target outside
    it readable.  Credential files sit at the top of their directories, or up to two levels
    down (``~/.config/gcloud/legacy_credentials/<account>/adc.json``): ``depth`` levels are
    looked at, at most ``limit`` entries per directory (an agent CLI's home holds session
    logs).  A linked directory (``~/.aws`` -> a dotfiles checkout) is scanned at its target."""
    out = []
    tops = dict.fromkeys(os.path.realpath(p) for p in paths)
    todo = [(top, depth) for top in tops if os.path.isdir(top)]
    while todo:
        d, left = todo.pop()
        try:
            with os.scandir(d) as it:
                for n, e in enumerate(it):
                    if n >= limit:
                        break
                    if e.is_symlink():
                        # Files and directories only: bwrap can't mask a socket (codex 0.173.0:
                        # "Can't create file", e.g. ~/.codex's daemon sockets), and commands
                        # can't connect to one anyway.
                        target = os.path.realpath(e.path)
                        if os.path.isfile(target) or os.path.isdir(target):
                            out.append(target)
                    elif left > 1 and e.is_dir(follow_symlinks=False):
                        todo.append((e.path, left - 1))
        except OSError:
            continue
    return out


def _env_credential_paths(env: dict[str, str]) -> list[str]:
    homes = {str(Path.home())} | ({env["HOME"]} if os.path.isabs(env.get("HOME") or "") else set())
    rel = (".ssh", ".gnupg", ".config/gh", ".config/git/credentials", ".config/gcloud", ".config/hub",
           ".config/github-copilot", ".config/agent-bus", ".aws", ".azure", ".kube", ".docker", ".netrc",
           ".git-credentials", ".npmrc", ".pypirc", ".cargo/credentials", ".cargo/credentials.toml", ".password-store",
           ".local/share/keyrings", ".codex", ".claude", ".claude.json", ".gemini", ".copilot",
           ".config/fish", ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile", *_ZSH_STARTUP,
           ".kshrc", ".mkshrc", ".cshrc", ".tcshrc", ".login")
    paths = [os.path.join(h, r) for h in homes for r in rel]
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg and os.path.isabs(xdg):
        paths += [os.path.join(xdg, r) for r in ("gh", "git/credentials", "gcloud", "hub", "github-copilot",
                                                 "agent-bus", "fish")]
    data = env.get("XDG_DATA_HOME")
    if data and os.path.isabs(data):
        paths.append(os.path.join(data, "keyrings"))
    cargo = env.get("CARGO_HOME")
    if cargo and os.path.isabs(cargo):
        paths += [os.path.join(cargo, "credentials"), os.path.join(cargo, "credentials.toml")]
    # Startup files at the places the environment names (#17): zsh reads them from $ZDOTDIR,
    # bash -c from $BASH_ENV and sh from $ENV.  A file only: masking a directory named there
    # could hide the copy itself.
    zdot = env.get("ZDOTDIR")
    if zdot and os.path.isabs(zdot):
        paths += [os.path.join(zdot, f) for f in _ZSH_STARTUP]
    for var in ("BASH_ENV", "ENV"):
        # bash expands the value first; only plain $VAR and ${VAR} references are followed here,
        # never a command substitution or other expansion.
        path = _expand_vars(env.get(var) or "", env)
        # Not a directory (it could hold the copy) or a device such as /dev/null (a mask over it
        # would break redirections): a regular file, or one that doesn't exist yet.
        if os.path.isabs(path) and (os.path.isfile(path) or not os.path.exists(path)):
            paths.append(path)
    for var in ("GH_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "AGY_CONFIG_DIR", "COPILOT_HOME",
                "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG",
                "AZURE_CONFIG_DIR", "DOCKER_CONFIG", "NETRC", "NPM_CONFIG_USERCONFIG", "GNUPGHOME", "PASSWORD_STORE_DIR"):
        if os.path.isabs(env.get(var) or ""):
            paths.append(env[var])
    paths += [p for p in (env.get("KUBECONFIG") or "").split(os.pathsep) if os.path.isabs(p)]
    return paths


# zsh's startup files, and the compiled forms (`zcompile`) it reads in their place.
_ZSH_STARTUP = tuple(f + ext for f in (".zshenv", ".zprofile", ".zshrc", ".zlogin", ".zlogout") for ext in ("", ".zwc"))


def _expand_vars(value: str, env: dict[str, str]) -> str:
    """``value`` with its ``$NAME`` and ``${NAME}`` references taken from ``env`` (unset ones
    empty), as a shell expands them; anything else, such as ``$(cmd)``, is left as written."""
    return re.sub(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))",
                  lambda m: env.get(m.group(1) or m.group(2), ""), value)


def _within_path(path: str, top: str) -> bool:
    return os.path.commonpath([path, top]) == top


class ClaudeAdapter(Adapter):
    agent = "claude"
    # 2: --tools limits the built-in tool inventory, not just what is pre-approved (issue #46).
    # 3: one --settings of agent-bus's own: awsAuthRefresh off, and the configured env (#36).
    # 4: dontAsk instead of plan mode, and a --permission-mode in the configured args dropped
    # (#110).
    # 5: a review turn also gets its pinned head's read-only snapshot with --add-dir (#111).
    # 6: --setting-sources user: the checkout's own .claude/settings*.json don't load (#98).
    # 7: a review pass with check-ins takes its prompt as stream-json input, and its stdin stays
    # open for them until the result (#292).
    # 8: a review turn in a repo with peer_commands, for a participant with offline_commands, may
    # run commands through agent-bus's run_in_copy MCP tool (#17): an --mcp-config naming the
    # worker's own agent-bus server, that one tool pre-approved, a scrubbed environment and the
    # grant's name; no Bash, Edit or Write.
    # 9: the launch gate (#32, t-3d0f71 P4): our --settings also turn off every hook
    # (disableAllHooks) and claude.ai connectors (disableClaudeAiConnectors), and while the gate is
    # on, each run's system/init event is checked (``init_problem``).
    # 10: while the gate is on, every turn takes its prompt as stream-json input, held until its
    # answers to `initialize` and `mcp_status` (permission mode, sign-in, MCP servers) match the
    # turn's evidence (``handshake_problem``, codex-5 on PR #347).
    # 11: while the gate is on, a run's system/init must also list no plugin but those its launch's
    # fingerprint took in, from the same folders (``plugins_problem``; #32, t-e886b1 item 2).
    recipe = "11"
    # Claude Code 2.1.337 (live probe 2026-12-07, docs/mid-turn-check-ins.md): a user message
    # written to the stream-json stdin mid-turn reaches the model after its next tool call, in
    # the same turn, and it answered it there.
    checkin_mode = "steer"
    reports_cost = True  # the result event's total_cost_usd (claude_cost)
    known_events = frozenset({"system", "assistant", "user", "result", "rate_limit_event", "stream_event",
                              "control_response"})
    default_command = cfg.AGENT_INFO["claude"]["cli"]
    # Read-only tools only. No Bash at all: `jj`/`git` accept flags (--tool, --output,
    # --ext-diff) that run commands or write files, and reviews get the diff in the prompt.
    allowed_tools = ["Read", "Grep", "Glob", "WebSearch", "WebFetch"]
    web_tool_names = ("WebSearch", "WebFetch")
    # Claude Code can't confine a command to a disposable copy without its own Bash, which would
    # also see the turn's model credentials and the host: so, as for Antigravity (#17, t-2c5cba),
    # agent-bus runs a reviewer's commands itself (broker.py), when the human opts in
    # (offline_commands), through the run_in_copy tool of an agent-bus MCP server the turn loads
    # (``broker_mcp_config``).  Its built-in tools stay the read-only list above.
    runs_commands = True
    brokered = True
    # A command turn runs in its copy of the head, like Codex's and agy's: Claude Code 2.1.345
    # resumes a session by its id from another directory (live probe, 2026-12-11), so each
    # pass's new copy keeps the conversation.  Its other turns stay in the checkout (#249).
    commands_in_snapshot = True
    # Also once that directory is deleted (live probe, Claude Code 2.1.345, 2026-12-11: a session
    # started in a directory that was then removed resumed by id from another, remembering it; #344).
    resumes_elsewhere = True
    broker_server = "agent-bus"
    broker_tool = f"mcp__{broker_server}__run_in_copy"
    # The variables Claude Code's own model authentication reads: kept on a turn that runs
    # commands (the commands themselves get the broker's fixed environment, never these).  With
    # Bedrock or Vertex on, their AWS_ or Google variables too (``model_auth_keep``).
    model_auth_env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
                      "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL")

    # Configured args that would widen a command turn past its one server and one MCP tool: a
    # second --mcp-config (``--strict-mcp-config`` keeps every server passed that way), more
    # pre-approved tools, or no permission checks.  With one, the turn stays read-only (codex-2).
    broker_conflicts = ("--mcp-config", "--allowedTools", "--allowed-tools", "--dangerously-skip-permissions",
                        "--allow-dangerously-skip-permissions", "--permission-prompt-tool")
    # Configured args the launch gate refuses on any turn (#32, codex on t-3d0f71): they add MCP
    # servers or plugins, or widen what the turn may do without asking.
    widening_flags = (*broker_conflicts, "--plugin-dir")
    # MCP servers a system/init event may also list: none, but a live check's control turn (#32).
    init_extra_servers: frozenset = frozenset()
    # The plugins a system/init event may list besides the binary's own ("<name>@builtin"): those
    # the launch gate fingerprinted, {id: the folder it loads from} (``isolation.plugin_roots``),
    # set from the gate's answer for each turn; None: not checked (#32, t-e886b1 item 2).
    init_plugins: dict | None = None
    # Where Claude Code reads settings a turn loads (``--setting-sources user``, and managed
    # settings, which outrank everything): their ``env`` can switch Bedrock or Vertex on (codex-3).
    managed_settings = "/etc/claude-code/managed-settings.json"

    def cloud_providers(self) -> set[str]:
        """Which of Bedrock and Vertex this participant's Claude Code is switched to, by its
        environment, the configured env (also in our --settings), its user settings' and its
        managed settings' ``env``."""
        env = {**os.environ, **self.child_env()}
        sources = [env]
        home = env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME") or str(Path.home()), ".claude")
        for path in (os.path.join(home, "settings.json"), self.managed_settings):
            try:
                found = json.loads(Path(path).read_text()).get("env")
            except (OSError, UnicodeError, ValueError, AttributeError):
                continue
            if isinstance(found, dict):
                sources.append({k: v for k, v in found.items() if isinstance(v, str)})
        on = lambda k: any((src.get(k) or "").strip().lower() not in ("", "0", "false", "no")  # noqa: E731
                           for src in sources)
        return {p for p, k in (("bedrock", "CLAUDE_CODE_USE_BEDROCK"), ("vertex", "CLAUDE_CODE_USE_VERTEX")) if on(k)}

    def model_auth_keep(self) -> tuple[str, ...]:
        env = {**os.environ, **self.child_env()}
        keep = list(self.model_auth_env)
        clouds = self.cloud_providers()
        if "bedrock" in clouds:
            keep += [k for k in env if k.upper().startswith("AWS_")]
        if "vertex" in clouds:
            keep += [k for k in env if k.upper().startswith(("CLOUDSDK_", "GCLOUD_", "GOOGLE_"))]
        return tuple(dict.fromkeys(keep))

    def commands_unavailable(self) -> str | None:
        """Why this participant's review turns can't run commands through agent-bus (#17): the
        human hasn't opted in (``offline_commands``), its configured args would widen the turn
        (``broker_conflicts``), or the host can't run the sandbox (``broker.unavailable``).  The
        server is the worker's own build (``broker_command``)."""
        if not self.config.offline_commands(self.participant):
            return f"peers.{self.agent}.offline_commands is not set for {self.participant}"
        given = sorted({f for a in self.extra for f in self.broker_conflicts if a == f or a.startswith(f + "=")})
        if given:
            return (f"its configured args set {', '.join(given)}, which would widen a command turn past agent-bus's "
                    "one MCP tool")
        return broker.unavailable(self.config, participant=self.participant)

    def broker_command(self) -> list[str]:
        """The agent-bus MCP server a command turn starts: this very build (``cfg.own_command``),
        so the grant it reads is the format this worker wrote, a head build's included (codex-4)."""
        return cfg.own_command()

    def broker_mcp_config(self) -> str:
        """The --mcp-config of a turn that may run commands: one agent-bus server
        (``broker_command``).  Its environment names the grant and the turn's tag itself, whatever
        Claude Code passes on to a server, and keeps only PYTHONPATH's absolute entries: the server
        starts in the reviewed copy, where a relative one would import from (codex-1).  A module
        launch gets this package's own directory first on it."""
        cmd = self.broker_command()
        env = {"AGENT_BUS_PEER": str(self.commands.get("tag") or ""), broker.SPEC_ENV: self.commands["spec"],
               broker.WORK_ENV: self.commands.get("work") or broker.work_top()}
        py = {**os.environ, **self.child_env()}.get("PYTHONPATH")
        entries = [e for e in (py or "").split(os.pathsep) if os.path.isabs(e)]
        if "-m" in cmd:
            # A module launch finds the package this worker imported (codex-6): first, so the
            # server is this build whatever the worker's own working directory gave it.
            pkg = os.path.dirname(os.path.dirname(os.path.realpath(cfg.__file__)))
            entries = [pkg, *(e for e in entries if e != pkg)]
        if py is not None or entries:
            env["PYTHONPATH"] = os.pathsep.join(entries)
        return json.dumps({"mcpServers": {self.broker_server: {
            "type": "stdio", "command": cmd[0], "args": [*cmd[1:], "mcp", "--agent", self.agent], "env": env}}},
            sort_keys=True)

    def invocation(self, prompt, resume_id, cwd, add_dirs):
        # --strict-mcp-config with no --mcp-config loads no MCP servers at all.  --tools is
        # the session's whole built-in tool set (without it Bash, CronCreate and the rest stay
        # declared, only unapproved); --allowedTools pre-approves the same list.  dontAsk denies
        # whatever isn't pre-approved, rather than asking.  Plan mode was as locked down, but its
        # system prompt asks for a plan file and ExitPlanMode, which a headless reply can't
        # follow; dontAsk adds no instructions (Claude Code 2.1.331, live probes 2026-11-24: the
        # same five tools declared, Write "No such tool available", a resumed turn works; #110).
        tools = self.tool_list()
        # --setting-sources user: the checkout's .claude/settings.json and settings.local.json
        # don't load.  -p skips the trust dialog, so their hooks ran in a peer turn, and so did
        # their apiKeyHelper, and their env could point the CLI at another API endpoint;
        # disableAllHooks in our --settings stops the hooks but not those (Claude Code 2.1.331,
        # live probes 2026-11-24, #98).  A --add-dir's settings never loaded.
        # A turn that may run commands (#17) loads one MCP server, agent-bus's, and pre-approves
        # its run_in_copy alone; dontAsk denies its other tools (which refuse a peer anyway).
        brokered = bool(self.commands and self.commands.get("spec"))
        argv = [self.command, "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "dontAsk", "--strict-mcp-config", "--setting-sources", "user",
                "--tools", tools, "--allowedTools", f"{tools},{self.broker_tool}" if brokered else tools]
        if brokered:
            argv += ["--mcp-config", self.broker_mcp_config()]
        if self.stream_input:
            argv += ["--input-format", "stream-json"]
        if not self.web_search:  # removed from the session, not just left unapproved
            argv += ["--disallowedTools", ",".join(self.web_tool_names)]
        for d in add_dirs:
            argv += ["--add-dir", d]
        argv += self.setting_args()
        sid = resume_id
        if resume_id:
            argv += ["--resume", resume_id]
        else:
            sid = new_uuid()
            argv += ["--session-id", sid]
        argv += ["--settings", json.dumps(self.flag_settings(), sort_keys=True)]
        # Ours is the whole inventory, the only flag settings (a second --settings could turn
        # the credential refresh back on), the only permission mode (a later one wins) and the
        # only setting sources (one could load the checkout's settings again).
        argv += self.forwarded_args()
        if self.stream_input:
            return Invocation(argv=argv, stdin=self.stdin_message(self.headless + prompt), external_id=sid,
                              keep_stdin=True, handshake=self.handshake() if self.holds_prompt() else None,
                              handshake_ids=self.HANDSHAKE_IDS if self.holds_prompt() else ())
        return Invocation(argv=argv, stdin=self.headless + prompt, external_id=sid)

    # The startup questions a gated turn asks before its prompt (#32, codex-5 on PR #347).  With
    # stream-json input Claude Code reads its first user message before it starts a turn, and
    # answers these control requests before any (Claude Code 2.1.345, live probe 2026-12-11:
    # nothing on stdout and no model request until a user message; `initialize` gives the
    # permission mode and sign-in, `mcp_status` every MCP server, a --mcp-config one included).
    HANDSHAKE_IDS = ("agent-bus-initialize", "agent-bus-mcp-status")
    # The sign-in a turn may start with: the claude.ai one, no API key (the live check's stub turns
    # set their own).  Never shown: the answer's account also holds the email address.
    key_sources: frozenset = frozenset({"none"})
    stop_after_handshake: str | None = None  # set by the live check only

    def holds_prompt(self) -> bool:
        return self.checks_init()

    def handshake(self) -> str:
        return "".join(json.dumps({"type": "control_request", "request_id": rid, "request": {"subtype": sub}}) + "\n"
                       for rid, sub in zip(self.HANDSHAKE_IDS, ("initialize", "mcp_status")))

    def handshake_problem(self, rid: str, resp: object) -> str | None:
        """Why the answer to a startup question contradicts the turn's isolation; None when it
        matches ``expected_init`` (and the sign-in ``key_sources``)."""
        if not isinstance(resp, dict) or resp.get("subtype") != "success" or not isinstance(resp.get("response"), dict):
            return "no usable answer to agent-bus's startup check"
        body = resp["response"]
        exp = self.expected_init()
        if rid == self.HANDSHAKE_IDS[0]:
            mode = body.get("current_permission_mode")
            if mode != exp["permission"]:
                return f"permission mode {_safe_name(mode)}, not {exp['permission']}"
            acct = body.get("account") if isinstance(body.get("account"), dict) else {}
            # A claude.ai sign-in gives no apiKeySource (Claude Code 2.1.345, live 2026-12-11).
            # Anything but a string there is refused, never looked up (codex-10 on PR #347).
            source = acct.get("apiKeySource", "none")
            if (acct.get("apiProvider") != "firstParty" or not isinstance(source, str)
                    or source not in self.key_sources):
                return (f"another sign-in than agent-bus's check covers (provider {_safe_name(acct.get('apiProvider'))}, "
                        f"API key source {_safe_name(acct.get('apiKeySource'))})")
            return None
        servers = body.get("mcpServers")
        if not isinstance(servers, list) or not all(isinstance(x, dict) and isinstance(x.get("name"), str)
                                                    for x in servers):
            return "no readable MCP server list"
        extra = sorted({_safe_name(n) for n in {x["name"] for x in servers} - exp["servers"]})
        return f"MCP server(s) agent-bus didn't load: {', '.join(extra[:5])}" if extra else None

    def check_handshake(self, obj: dict, st: StreamState) -> None:
        """An answer to a startup question (``handshake``): a contradiction stops the CLI with its
        prompt never sent; once both are answered as expected, the prompt goes in."""
        resp = obj.get("response") if isinstance(obj.get("response"), dict) else {}
        rid = resp.get("request_id")
        if st.abort or rid not in self.HANDSHAKE_IDS or rid not in st.handshake:
            return  # once refused, no later answer can release the prompt
        try:
            why = self.handshake_problem(rid, resp)
        except Exception as e:  # noqa: BLE001 - an answer it can't judge is refused (codex-10 on PR #347)
            why = f"an answer agent-bus's startup check can't read ({type(e).__name__})"
        st.handshake.discard(rid)
        if why:
            st.abort = (f"ISOLATION_UNVERIFIED: {self.participant}'s Claude Code started with {why}; its prompt was "
                        "never sent")
        elif not st.handshake:
            if self.stop_after_handshake:  # the live check's resume of a real session: no prompt at all
                st.abort = self.stop_after_handshake
            else:
                st.released.set()

    def stdin_message(self, text: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"

    def forwarded_args(self) -> list[str]:
        """The configured args as a turn passes them: without the flags agent-bus sets itself
        (doctor scans these, #265 codex-2)."""
        # And the input format: a review pass with check-ins sets its own (#292).
        return _strip_flags(self.extra_args(), {"--tools", "--settings", "--permission-mode", "--setting-sources",
                                                "--input-format"})

    def tool_list(self) -> str:
        return ",".join(t for t in self.allowed_tools if self.web_search or t not in self.web_tool_names)

    def isolation_request(self):
        tools = self.tool_list()
        if self.commands and self.commands.get("spec"):
            return {"write": ["--permission-mode dontAsk", f"--tools {tools}",
                              f"--allowedTools {tools},{self.broker_tool}", "--setting-sources user",
                              '"disableAllHooks": true'],
                    "mcp": ["--strict-mcp-config", f"--mcp-config {self.broker_server} (agent-bus, run_in_copy only)",
                            '"disableClaudeAiConnectors": true']}
        return {"write": ["--permission-mode dontAsk", f"--tools {tools}", f"--allowedTools {tools}",
                          "--setting-sources user", '"disableAllHooks": true'],
                "mcp": ["--strict-mcp-config", '"disableClaudeAiConnectors": true']}

    def flag_settings(self) -> dict:
        """Settings passed with --settings, which outrank the user's own (the project's don't load)
        (Claude Code 2.1.330, live probe 2026-11-23; only managed settings outrank them):
        - ``awsAuthRefresh`` off: with expired AWS credentials Claude Code runs it even in
          print mode, and it is typically an interactive `aws sso login` (#36);
        - the configured env, since a settings file's ``env`` beats the process env, so
          AWS_REGION or AWS_PROFILE from ~/.claude/settings.json would win otherwise;
        - ``disableAllHooks``: no hook of the user's settings or plugins runs in a peer turn (only
          managed settings, which the launch gate refuses, could add one back), and
          ``disableClaudeAiConnectors``: no claude.ai connector loads, besides --strict-mcp-config
          (#32, t-3d0f71 P4; Claude Code 2.1.345)."""
        out: dict = {"awsAuthRefresh": "", "disableAllHooks": True, "disableClaudeAiConnectors": True}
        env = self.config.peer_env(self.participant)
        if env:
            out["env"] = env
        return out

    def widening_args(self) -> list[str]:
        """The ``widening_flags`` the configured args set, as a turn passes them (up to a "--")."""
        args = self.forwarded_args()
        args = args[:args.index("--")] if "--" in args else args
        return sorted({f for a in args for f in self.widening_flags if a == f or a.startswith(f + "=")})

    def checks_init(self) -> bool:
        """Whether each run's system/init event is checked: while the launch gate covers Claude."""
        from . import isolation
        return self.agent in isolation.GATED

    def expected_init(self) -> dict:
        """What a run's system/init event may show (#32, t-3d0f71 P4): the built-in tools of
        ``tool_list``, the MCP servers this turn loads (agent-bus's, on a turn that runs commands;
        none otherwise) and their tools, and dontAsk."""
        servers = {self.broker_server} if self.commands and self.commands.get("spec") else set()
        return {"tools": set(self.tool_list().split(",")), "servers": servers | set(self.init_extra_servers),
                "permission": "dontAsk"}

    def init_problem(self, obj: dict) -> str | None:
        """Why a system/init event contradicts the turn's isolation (``expected_init``): another
        permission mode, a built-in tool agent-bus didn't give it, an MCP server it didn't load or a
        tool of one; None when it matches.  A server it loads that failed to connect is no
        isolation problem (that turn just can't run commands)."""
        exp = self.expected_init()
        mode = obj.get("permissionMode")
        if mode != exp["permission"]:
            return f"permission mode {_safe_name(mode)}, not {exp['permission']}"
        tools, servers = obj.get("tools"), obj.get("mcp_servers")
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            return "no readable tool list"
        if not isinstance(servers, list) or not all(isinstance(s, dict) and isinstance(s.get("name"), str)
                                                    for s in servers):
            return "no readable MCP server list"
        extra = sorted({_safe_name(n) for n in {s["name"] for s in servers} - exp["servers"]})
        if extra:
            return f"MCP server(s) agent-bus didn't load: {', '.join(extra[:5])}"
        prefixes = tuple(f"mcp__{s}__" for s in exp["servers"])
        odd = sorted({_safe_name(t) for t in tools
                      if not (t.startswith(prefixes) if t.startswith("mcp__") else t in exp["tools"])})
        if odd:
            return f"tool(s) agent-bus didn't give it: {', '.join(odd[:5])}"
        return self.plugins_problem(obj.get("plugins"))

    # Plugin sources a turn may list without a fingerprint of their own (#32, t-e886b1): the
    # binary's own ("@builtin", its executable's), a skills folder's (skills only, which a turn
    # can't use), and claude.ai's synced ones, fetched anew as each session starts, so no check
    # before a launch can hold them (``doctor.CLAUDE_PLUGIN_INERT_KEYS``): a turn's own checks
    # bound them, as they did before plugins were checked here.
    unfingerprinted_plugins = ("@builtin", "@skills-dir", "@synced")

    def plugins_problem(self, plugins: object) -> str | None:
        """Why a system/init event's plugin list contradicts the launch's fingerprint
        (``init_plugins``): a plugin it didn't take in (but ``unfingerprinted_plugins``), or one
        loaded from another folder than the one whose content it took in."""
        if self.init_plugins is None:
            return None
        if not isinstance(plugins, list) or not all(isinstance(x, dict) and isinstance(x.get("source"), str)
                                                    for x in plugins):
            return "no readable plugin list"
        odd, moved = set(), set()
        for x in plugins:
            src = x["source"]
            if src.endswith(self.unfingerprinted_plugins) and (x.get("path") == "builtin") == src.endswith("@builtin"):
                continue
            roots = self.init_plugins.get(src)
            if roots is None:
                odd.add(_plugin_id(src))
            elif not isinstance(x.get("path"), str) or os.path.realpath(x["path"]) not in roots:
                moved.add(_plugin_id(src))
        if odd:
            return f"plugin(s) agent-bus's fingerprint didn't take in: {', '.join(sorted(odd)[:5])}"
        if moved:
            return f"plugin(s) loaded from another folder than the one fingerprinted: {', '.join(sorted(moved)[:5])}"
        return None

    def check_init(self, obj: dict, st: StreamState) -> None:
        """The launch gate's check of a run's own startup (#32, t-3d0f71 P4): its system/init event
        must match ``expected_init``, and must come before anything of the model's.  Either way, a
        failure stops the CLI before the model's next call (``st.abort``)."""
        typ = obj.get("type")
        if typ == "system" and obj.get("subtype") == "init":
            why = self.init_problem(obj)
            if why:
                st.abort = (f"ISOLATION_UNVERIFIED: {self.participant}'s Claude Code started with {why}; the turn "
                            "was stopped before the model's first call")
            else:
                st.init_checked = True
        elif typ in ("assistant", "user", "result") and not st.init_checked:
            st.abort = (f"ISOLATION_UNVERIFIED: {self.participant}'s Claude Code went on without a system/init event "
                        "to check; the turn was stopped")

    def parse_line(self, obj, st, emit):
        typ = obj.get("type")
        if obj.get("session_id"):
            st.external_id = obj["session_id"]
        if typ == "system" and obj.get("subtype") == "init" and isinstance(obj.get("apiKeySource"), str):
            st.key_source = _safe_name(obj["apiKeySource"])
        if typ == "control_response":
            self.check_handshake(obj, st)
            return
        if self.checks_init():
            self.check_init(obj, st)
            if st.abort:
                return
        if typ == "assistant":
            if isinstance(obj.get("error"), str):  # an API error the CLI turned into a message
                st.api_error = obj["error"]
                st.api_status = _num(obj.get("api_error_status"))
            for block in obj.get("message", {}).get("content", []) or []:
                if block.get("type") == "text" and block.get("text"):
                    st.text_parts.append(block["text"])
                    emit_text(emit, block["text"])
                elif block.get("type") == "tool_use":
                    inp = block.get("input") or {}
                    hint = (inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("query")
                            or inp.get("url") or "")
                    emit("tool", _short(f"{block.get('name')} {hint}".strip()))
                    if isinstance(block.get("id"), str):
                        st.tool_names[block["id"]] = _safe_name(block.get("name"))
        elif typ == "user":
            # A tool's result comes back as the user's turn; is_error marks a failed call (a
            # command that exited non-zero, a denied or invalid call), so `tail --events-only`
            # tells it apart from one that worked (#161).
            content = (obj.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    st.boundary = True
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error") is True:
                    name = st.tool_names.get(block.get("tool_use_id"), "tool")
                    emit("tool_failed", _short(f"{name}: {_tool_text(block.get('content'))}", 200))
        elif typ == "system" and obj.get("subtype") == "api_retry":
            # The CLI retrying a failed API call itself: worth seeing when a turn hangs (a
            # region that doesn't resolve retries 10 times).  Its own fields only, checked.
            kind = obj.get("error") if isinstance(obj.get("error"), str) and _WORD.fullmatch(obj["error"]) else "?"
            emit("api_retry", f"api retry {_num(obj.get('attempt'))}/{_num(obj.get('max_retries'))}: {kind}")
        elif typ == "rate_limit_event" and isinstance(obj.get("rate_limit_info"), dict):
            st.rate_limit = obj["rate_limit_info"]
            st.rate_limit_at = time.time()  # when the reading arrived, not when the turn ends
        elif typ == "result":
            st.done, st.done_at = True, time.time()
            if obj.get("is_error") and _num(obj.get("api_error_status")) is not None:
                st.api_status = obj["api_error_status"]
            st.usage = usage_from(obj.get("usage"), CLAUDE_USAGE)
            st.cost = claude_cost(obj, st.key_source) or st.cost
            thinking = (obj.get("usage") or {}).get("output_tokens_details") if isinstance(obj.get("usage"), dict) else None
            if isinstance(thinking, dict) and _num(thinking.get("thinking_tokens")) is not None:
                st.usage = {**(st.usage or {}), "thinking": thinking["thinking_tokens"]}
            if obj.get("is_error"):
                st.error = _short(str(obj.get("result") or obj.get("subtype") or "error"), 800)
            if isinstance(obj.get("result"), str):
                st.final = obj["result"]

    quota_patterns = (r"usage limit reached", r"hit your (?:usage )?limit", r"out of (?:extra )?usage")

    def usage_limits(self, st):
        # rate_limit_event.rate_limit_info.unifiedWindows, e.g. {"five_hour": {"utilization":
        # 0.58, "resetsAt": 1795423800, "status": "allowed"}, "seven_day": {...}}: Claude Code
        # 2.1.330, live probe 2026-11-23 (tests/data/streams/claude-*.jsonl, scrubbed).
        windows = (st.rate_limit or {}).get("unifiedWindows")
        if not isinstance(windows, dict):
            return None
        out = [_limit(name, w.get("utilization"), resets_at=w.get("resetsAt"))
               for name, w in windows.items() if isinstance(w, dict)]
        return [{**w, "observed_at": st.rate_limit_at} for w in out if w] or None

    def classify(self, st, error):
        # Credentials (#36): Claude Code's own error type, else the AWS SDK's wording.  First:
        # an earlier step's "allowed" rate-limit status says nothing about them.
        if st.api_error in _CLAUDE_AUTH_ERRORS or any(re.search(p, error) for p in _AWS_AUTH):
            return {"resets_at": None, "source": "auth"}
        # Structured: the effective rate-limit status says this request was rejected, and
        # no overage covers it.  Seen live on Claude Code 2.1.x as status allowed/rejected.
        info = st.rate_limit
        if info is not None:
            # The structured status is authoritative: "allowed", or covered by overage,
            # means this failure wasn't the usage limit, whatever the error text says.
            if info.get("status") == "rejected" and not info.get("isUsingOverage"):
                reset = info.get("resetsAt")
                return {"resets_at": float(reset) if isinstance(reset, (int, float)) and reset > 0 else None,
                        "source": "structured"}
            return None
        if self.config.bedrock(self.participant):
            # Bedrock sends no rate_limit_event (live probe 2026-11-23); its limits come as
            # errors once the CLI's own retries are spent.  Wording from the AWS docs.
            if any(re.search(p, error, re.IGNORECASE) for p in _BEDROCK_QUOTA):
                return {"resets_at": _reset_from_text(error), "source": "heuristic"}
            if st.api_status == 429 or any(re.search(p, error) for p in _BEDROCK_THROTTLE):
                return {"resets_at": _reset_from_text(error), "source": "throttle"}
        return super().classify(st, error)

    def misconfigured(self, st, error):
        # A wrong model id or inference profile, a region without it, or no access to it:
        # Bedrock answers all of them alike (live probes 2026-11-23, tests/data/bedrock).
        return st.api_error == "model_not_found" or any(re.search(p, error) for p in _BEDROCK_CONFIG)


_WORD = re.compile(r"[a-z0-9_]{1,40}")
# Claude Code's API error types for credentials it couldn't load or that were refused.  Seen
# live: cloud_credential_error (missing SSO token, 2.1.330).
_CLAUDE_AUTH_ERRORS = frozenset({"cloud_credential_error", "authentication_failed"})
# AWS SDK credential failures (the first one seen live, the rest as AWS documents them).
# AccessDeniedException is not one: the credentials worked, the model isn't allowed.
_AWS_AUTH = (r"Could not load AWS credentials", r"SSO session .{0,80}(?:not found|expired|invalid)",
             r"\bExpiredToken(?:Exception)?\b", r"security token included in the request is (?:expired|invalid)",
             r"\bUnrecognizedClientException\b", r"\bInvalidSignatureException\b")
# Bedrock's account quotas (ServiceQuotaExceededException; "Too many tokens per day" for the
# daily token quota): a usage block for that model and region.
_BEDROCK_QUOTA = (r"\bServiceQuotaExceededException\b", r"too many tokens per day")
# Request-rate throttling (ThrottlingException, HTTP 429): a short cooldown.
_BEDROCK_THROTTLE = (r"\bThrottlingException\b", r"\bToo many requests\b", r"\b429 Too many")
# The model or region refused: Bedrock's ValidationException wording (seen live) and an
# AccessDeniedException for a model the account or region has no access to (documented).
_BEDROCK_CONFIG = (r"provided model identifier is invalid", r"with on-demand throughput isn.t supported",
                   r"\bAccessDeniedException\b", r"(?:don't|do not) have access to the model")

CLAUDE_USAGE = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens",
                "cache_write": "cache_creation_input_tokens"}
CODEX_USAGE = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cached_input_tokens",
               "cache_write": "cache_write_input_tokens", "thinking": "reasoning_output_tokens"}


# Codex stream items that are tool calls: a "resume" check-in stops the turn once one completes (#292).
_CODEX_TOOL_ITEMS = frozenset({"command_execution", "web_search", "mcp_tool_call", "file_change", "collab_tool_call"})


def codex_usage(raw: object) -> dict | None:
    """codex's counters in agent-bus's terms.  Its input_tokens is the whole prompt, cached
    part included (live probe, codex-cli 0.172.0: 18033 input, 13952 of them cached), while
    every other CLI reports only the input it didn't read from the cache: "input" here is
    that fresh part too, so cached and uncached input mean the same for every agent (#101)."""
    u = usage_from(raw, CODEX_USAGE)
    if u and "input" in u:
        u["input"] = max(0, u["input"] - u.get("cache_read", 0) - u.get("cache_write", 0))
    return u


AGY_USAGE = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens",
             "thinking": "thinking_tokens"}

# "Individual quota reached. ... Resets in 2h26m14s." seen live from agy 1.5.13 on 2026-11-22.
_AGY_QUOTA = (r"quota reached", r"quota (?:exceeded|exhausted|has been exhausted)", r"exhausted (?:your|the) quota",
              r"(?:out of|insufficient|no remaining) (?:ai )?credits", r"usage limit (?:reached|exceeded)")

_CODEX_KEY = re.compile(r"[A-Za-z0-9_-]+")


# Codex features switched off for every headless turn, after the configured args so they
# can't turn one back on (codex 0.171.0, live probes 2026-11-23):
# - apps: a codex_apps MCP server that `codex mcp list` doesn't show and the read-only sandbox
#   doesn't cover (plugin management, site publishing and more; issue #46).
# - goals: create_goal/update_goal keep a goal on the thread that outlives the turn.
# - image_generation: image_gen makes an image and saves it outside the sandbox's reach.
# - tool_suggest: request_plugin_install, which installs a plugin into ~/.codex.  It wasn't
#   declared in the probes once apps was off, so this is belt and braces.
# - hooks: hooks from the checkout's .codex/hooks.json or a [hooks] table in its
#   .codex/config.toml, which codex loads in a trusted project.  A hook runs a command outside
#   the turn's tools and sees the prompt.  No probe of 0.172.0 saw one run in `exec`, even with
#   --dangerously-bypass-hook-trust, so this is belt and braces too; it also turns off your own
#   hooks for peer turns (#98).
# - plugins: a trusted project's .codex/config.toml can add a local marketplace and enable a
#   plugin from it, even one your own config disables, and that plugin's bundled MCP servers
#   then load (live probe, codex 0.172.0, 2026-11-25: `codex mcp list --json` listed the
#   plugin's server and `codex exec` launched it; a plugin that isn't installed didn't load).
#   `-c mcp_servers.<name>.enabled=false` can't switch a plugin's server off (codex rejects
#   the half-defined entry: "invalid transport"), so plugins are off for peer turns, yours
#   included, and the MCP listing runs with them off too (#124).
# Left on: the collaboration tools (spawn_agent, send_message, ...).  No switch removes them
# (features.multi_agent and multi_agent_v2 = false don't: the model's catalog entry picks
# multi-agent v2), and a spawned agent is a thread of the same process with the same config:
# a probe's sub-agent got `Read-only file system` for `touch`.  They can't act outside the
# sandbox; they only cost tokens.  Also left on, as harmless (codex 0.173.0, #54: the tools a
# turn declares, read from its request to a local model stub, are the same as 0.171.0's):
# code mode's exec and wait (JavaScript in a V8 isolate whose only way out is the nested
# exec_command and apply_patch, which run in the turn's sandbox), request_user_input,
# request_user_input_async and send_message_to_user_async (they talk to the user, who in
# `codex exec` is only the turn's own output), and clock.sleep (bounded by the turn timeout).
CODEX_FEATURES_OFF = ("apps", "goals", "image_generation", "tool_suggest", "hooks", "plugins")
# Flags that pick a sandbox or approval mode themselves, so they'd beat our `-c` overrides,
# and ones that change the repo or codex's own state outside the sandbox: --worktree creates
# a managed git worktree, and --trust saves trust for the project (MCP commands included).
# --yolo and --not-so-yolo are hidden aliases codex exec 0.171.0 accepts; it doesn't take
# abbreviated long flags (`--dangerously` is rejected).  --dangerously-bypass-hook-trust runs
# hooks nobody reviewed, and --ignore-rules is agent-bus's own (codex rejects it twice).
_CODEX_SANDBOX_FLAGS = {"-s", "--sandbox"}
_CODEX_SANDBOX_BOOL_FLAGS = {"--dangerously-bypass-approvals-and-sandbox", "--yolo", "--not-so-yolo",
                             "--approve-for-me", "--worktree", "--trust", "--dangerously-bypass-hook-trust",
                             "--ignore-rules"}


# A review turn that runs commands (#17): its permission profile's name, and what a configured
# arg may not set, since ours decides (a later -c can't be relied on to replace a whole table,
# and another profile, sandbox mode or writable directory would widen it).
CODEX_PROFILE = "agent_bus_review"
# The commands' NO_PROXY (and no_proxy) with network on (#356), set by PEER_SHELL_STARTUP:
# loopback names only, so a test's own server is reached directly and nothing else skips codex's
# proxy.
LOOPBACK_NO_PROXY = "localhost,127.0.0.1,::1"
# The copy's temporary directory (``snapshot.copy_tmp``), as a codex command turn's environment
# names it: PEER_SHELL_STARTUP exports it as TMPDIR, TMP and TEMP (#374).
PEER_TMP_ENV = "AGENT_BUS_TMPDIR"
# Package data (pyproject.toml): read-only where agent-bus is installed, outside any copy.
PEER_SHELL_STARTUP = Path(__file__).resolve().parent / "peer_shell" / ".zshenv"
# A writable turn's commands' startup file (PR 2 of #17 stage 2): the same NO_PROXY, and the
# per-file size cap (``ulimit -f``, soft and hard, which an unprivileged command can't raise).
WRITABLE_SHELL_STARTUP = Path(__file__).resolve().parent / "peer_shell_writable" / ".zshenv"


def writable_shell_startup() -> tuple[str, str]:
    """BASH_ENV and ZDOTDIR for a writable turn's commands, whatever its network: WRITABLE_SHELL_STARTUP,
    which caps the size of every file they write (``writable.MAX_FILE_BYTES``) and sets NO_PROXY as
    PEER_SHELL_STARTUP does.  The cap can't go on the CLI itself: Codex's own state files (its
    sqlite logs) are far larger.  A turn is refused if the file is missing (a broken install)."""
    path = WRITABLE_SHELL_STARTUP
    if not path.is_file():
        raise PeerSetupError(f"PEER_SETUP: agent-bus's startup file for a writable turn's commands is missing "
                             f"({path}): reinstall agent-bus.")
    return str(path), str(path.parent)


def peer_shell_startup() -> tuple[str, str]:
    """BASH_ENV and ZDOTDIR for a codex review turn's commands: PEER_SHELL_STARTUP, which sets
    NO_PROXY to the loopback names (#356, for a turn with network on) and the temporary directory
    to the copy's (#374), and nothing else.  A turn is refused if it is missing (a broken
    install): its prompt says loopback works directly, and names $TMPDIR."""
    path = PEER_SHELL_STARTUP
    if not path.is_file():
        raise PeerSetupError(f"PEER_SETUP: agent-bus's startup file for Codex reviewers' commands is missing "
                             f"({path}): reinstall agent-bus.")
    return str(path), str(path.parent)
_CODEX_COMMAND_FLAGS = {"-P", "--permission-profile", "--add-dir", "-p", "--profile"}
_CODEX_COMMAND_KEYS = {"default_permissions", "permission_profile", "permissions", "permissions.", "sandbox_mode",
                       "features", "allow_login_shell",
                       "sandbox_workspace_write", "sandbox_workspace_write.", "shell_environment_policy",
                       "shell_environment_policy.", "features.network_proxy", "features.network_proxy.",
                       "network_proxy", "network_proxy."}


def _toml_table(d: dict[str, str | int]) -> str:
    """An inline TOML table of string keys and string or integer values (JSON's string escapes
    are TOML's)."""
    return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)}={json.dumps(v, ensure_ascii=False)}"
                           for k, v in d.items()) + "}"


def _repo_dirs(start: str) -> list[Path]:
    """``start`` and its parents up to the repository root (only ``start`` outside a repo).
    The parents are walked from the normalized path (no ``..``) and, when a symlink leads
    elsewhere, from the resolved one too.  A ``.git`` directory without a HEAD is no root to
    Codex 0.180.0, which looks further up for one (git-utils/src/trust.rs ``find_checkout``);
    earlier builds stop at it.  So the walk goes on past it, and if there is no other root it
    ends there."""
    out: list[Path] = []
    for base in dict.fromkeys((Path(os.path.abspath(start)), Path(start).resolve())):
        dirs = []
        headless = 0  # how many directories lead to the first .git without a HEAD
        for d in (base, *base.parents):
            dirs.append(d)
            git = d / ".git"
            if git.is_dir() and not (git / "HEAD").exists():
                headless = headless or len(dirs)
            elif git.exists() or (d / ".jj").exists():
                break
        else:
            dirs = dirs[:headless or 1]
        out += [d for d in dirs if d not in out]
    return out


# Keys a trusted project's .codex/config.toml may set (codex ignores only notify, the model
# providers and a few others there) that make codex write or run something on the host,
# outside the read-only sandbox: sqlite_home and log_dir move its state and log databases to a
# directory the checkout picks (live probe, codex 0.172.0, 2026-11-24: both were created
# there), and the js_repl keys pick the node binary and modules it runs (#98).
_CODEX_PROJECT_HOST_KEYS = ("sqlite_home", "log_dir", "js_repl_node_path", "js_repl_node_module_dirs")


def _codex_project_check(cwd: str) -> None:
    """Refuse a checkout whose own .codex/config.toml (in the turn's directory or a parent up
    to the repository root) sets a key in ``_CODEX_PROJECT_HOST_KEYS``.  Codex loads it only in
    a trusted project, and a `-c` override can't make a project untrusted; agent-bus can't tell
    trust from here, so any such key fails the turn."""
    import tomllib
    found = []
    for d in _repo_dirs(cwd):
        f = d / ".codex" / "config.toml"
        if not f.is_file():
            continue
        try:
            data = tomllib.loads(f.read_text())
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
            raise PeerSetupError(f"PEER_SETUP: can't read {f} to check it for Codex settings that act outside the "
                                 f"sandbox ({e}); refusing to run the turn") from e
        keys = [k for k in _CODEX_PROJECT_HOST_KEYS if k in data]
        if keys:
            found.append(f"{f} ({', '.join(keys)})")
    if found:
        raise PeerSetupError(
            "PEER_SETUP: this checkout's Codex config sets paths Codex writes to or runs outside the read-only "
            "sandbox (" + "; ".join(found) + "); refusing to run the turn. Remove them to review it with Codex.")


# Characters that make a Codex permission path a glob pattern (codex 0.173.0).
_GLOB_CHARS = re.compile(r"[*?\[\]]")


def _codex_glob_mask(path: str) -> tuple[str, int] | None:
    """A deny pattern that codex 0.173.0 matches to ``path``, a path with a glob character, and
    nothing else, and how many levels below its search root ``path`` lies; None if no pattern
    can (#277).  Codex reads any such key as a pattern (`contains_glob`, there's no literal form).
    On Linux it masks the regular files the pattern matches when a command starts, found by
    walking the directory before the first glob character, which it takes literally
    (`split_glob_pattern`, codex-rs/linux-sandbox/src/bwrap.rs), comparing names
    case-sensitively after trimming the pattern's trailing whitespace (the ignore crate's
    gitignore rules); its own read checks and macOS's Seatbelt read the whole pattern as a glob,
    in which a backslash escapes.  So only an existing regular file, spelled as its directories
    list it: not a directory, whose files the pattern wouldn't mask, nor a path that doesn't
    exist, which may appear as a directory or, in a case-insensitive directory, under another
    spelling; and no backslash or brace in the walked directory, no trailing whitespace and no
    control character."""
    if not os.path.isfile(path) or os.path.islink(path) or path != path.rstrip() or not path.isprintable():
        return None
    parts = path.split("/")
    first = next(i for i, part in enumerate(parts) if _GLOB_CHARS.search(part))
    root = "/".join(parts[:first])
    if not root or re.search(r"[\\{}]", root):  # codex won't walk from `/`
        return None
    # A case-insensitive directory finds a name spelled otherwise; the walk doesn't.
    try:
        if any(parts[i] not in os.listdir("/".join(parts[:i])) for i in range(first, len(parts))):
            return None
    except OSError:
        return None
    rest = "/".join(re.sub(r"([*?\[\]{}\\])", r"\\\1", part) for part in parts[first:])
    return f"{root}/{rest}", len(parts) - first


class CodexAdapter(Adapter):
    agent = "codex"
    # 2: the `apps` feature (its codex_apps MCP server) is switched off, and web search can be
    # (issue #46).
    # 3: goals, image_generation and tool_suggest off too; the sandbox and approval overrides
    # come after the configured args, whose own sandbox flags are dropped (issue #54).
    # 4: --ignore-rules, hooks off, and a checkout whose config moves codex's state is refused
    # (#98).
    # 5: plugins off, in the turn and in its MCP listing (#124).
    # 6: a review turn runs in its head's full snapshot, its CLI and PATH still resolved from
    # the checkout (launch_dir); `exec resume` looks the session up by id and takes the new directory (live probe, codex
    # 0.172.0, 2026-11-23: a session resumed from another directory ran there; #249).
    # 7: a review turn in a repo with peer_commands runs commands in a writable copy, under a
    # permission profile of agent-bus's own and without ~/.codex/config.toml; every resume
    # names its directory (`exec -C <dir> resume`: 0.173.0 resumed in the old one) (#17).
    # 8: a writable turn (#17 stage 2, PR 2) runs in a change workspace under writable_root, in a
    # systemd scope and a cgroup namespace of its own, its commands' files capped in size; every
    # command turn masks writable_root.
    # 9: a review turn's commands get TMPDIR, TMP and TEMP set to a directory in their copy, by
    # agent-bus's startup file, which a turn with network off now reads too (#374).
    recipe = "9"
    known_events = frozenset({"thread.started", "turn.started", "item.started", "item.updated", "item.completed",
                              "turn.completed", "turn.failed", "error"})
    default_command = cfg.AGENT_INFO["codex"]["cli"]
    # `turn.completed.usage` after `exec resume` counts every turn of the session so far
    # (codex 0.171.0, live probe 2026-11-23; tests/data/streams/codex-resume.jsonl too).
    session_usage = True
    # No mid-turn input in `codex exec` (stdin is read to EOF; `codex queue` didn't reach a running
    # exec), but a session stopped after a tool call and resumed with `exec resume` kept its
    # context and answered the check-in (codex-cli 0.174.0, live probes 2026-12-07,
    # docs/mid-turn-check-ins.md).  Its app server's turn/steer works too, but agent-bus doesn't
    # drive codex through the app server.
    checkin_mode = "resume"
    # Commands run in codex's read-only sandbox.
    shell = True
    snapshot_cwd = True
    # `exec -C <dir> resume <id>` also once the session's first directory is deleted (live probe,
    # codex-cli 0.175.0, 2026-12-11: it resumed the session there and remembered it; #344).
    resumes_elsewhere = True
    runs_commands = True
    model_auth_env = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")

    def mcp_servers(self, cwd: str) -> list[str]:
        """Live MCP servers as codex would load them in ``cwd`` (project config included).

        Raises if they can't be listed: without the list we can't switch them off,
        and running a peer with unknown integrations live is not read-only.
        """
        # Listed with the same config the turn runs with: every override and profile spelling,
        # then the switched-off features (plugins bring their own MCP servers; #124).
        off = [arg for feature in CODEX_FEATURES_OFF for arg in ("-c", f"features.{feature}=false")]
        argv = [self.executable(), *_codex_config_args(self.extra_args()), *off, "mcp", "list", "--json"]
        try:
            # With the turn's CODEX_HOME too: another home has its own config.toml (#66).  A turn
            # that runs commands reads none (--ignore-user-config, which `mcp list` lacks), so it
            # is listed with an empty home: switching off a server the turn doesn't load would
            # leave a half-defined one, which codex rejects.
            with tempfile.TemporaryDirectory(prefix="agent-bus-codex-") as empty:
                home = {"CODEX_HOME": empty} if self.commands else {}
                out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=30,
                                     env=self.anchored({**os.environ, **self.child_env(), **home}))
            if out.returncode != 0:
                raise PeerSetupError(f"`codex mcp list` failed: {out.stderr.strip()[:300]}")
            data = json.loads(out.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            raise PeerSetupError(f"could not list codex MCP servers to disable them: {e}") from e
        if not isinstance(data, list):
            raise PeerSetupError("unexpected `codex mcp list --json` output")
        # Every entry must be well formed: a server we can't name is one we can't switch
        # off, so a malformed entry fails the turn instead of being skipped (issue #32).
        for i, d in enumerate(data):
            # Name the entry and field only: a record can carry env vars or credential URLs.
            bad = ("not an object" if not isinstance(d, dict)
                   else "missing or empty `name`" if not isinstance(d.get("name"), str) or not d["name"]
                   else "`enabled` is not true/false" if not isinstance(d.get("enabled", True), bool) else None)
            if bad:
                raise PeerSetupError(f"unexpected entry #{i} in `codex mcp list --json`: {bad}")
        # Only servers that exist: overriding a missing one creates a half-defined entry
        # that codex rejects ("invalid transport").  agent-bus itself is also covered by
        # the AGENT_BUS_PEER guard even if it isn't listed here.
        return sorted({d["name"] for d in data
                       if isinstance(d, dict) and isinstance(d.get("name"), str) and d.get("enabled", True)})

    def __init__(self, config: Config, settings: dict | None = None, participant: str | None = None,
                 repo: str | None = None, read_repos: list[str] | tuple = ()):
        super().__init__(config, settings, participant, repo, read_repos)
        # A web_search="disabled" in peers.codex.args turns search off for the preamble and
        # the report too, so they say what the turn will really have.
        modes = [_codex_value(o) for o in _codex_overrides(self.extra) if _config_key(o) == "web_search"]
        if modes and modes[-1] == "disabled":
            self.web_search = False
        # The participant's own CODEX_HOME (#66): the turn runs with it, and its usage-limit
        # readings come from that home's rollout files.  None: the worker's own.
        home = config.codex_home(self.participant)
        self.home = Path(home) if home else None

    def child_env(self) -> dict[str, str]:
        env = super().child_env()
        return {**env, "CODEX_HOME": str(self.home)} if self.home else env

    def setting_args(self) -> list[str]:
        args = []
        if self.settings.get("model"):
            args += ["-m", self.settings["model"]]
        if self.settings.get("effort"):
            args += ["-c", f'model_reasoning_effort="{self.settings["effort"]}"']
        return args

    def extra_args(self) -> list[str]:
        # These features stay off: a features table is kept, and the final -c features.X=false
        # wins.  So do the sandbox and approval modes: flags that set them are dropped.
        flags, keys = set(_CODEX_SANDBOX_FLAGS), {f"features.{f}" for f in CODEX_FEATURES_OFF}
        if self.settings.get("model"):
            flags |= {"-m", "--model"}
            keys.add("model")
        if self.settings.get("effort"):
            keys.add("model_reasoning_effort")
        if not self.web_search:
            keys.add("web_search")
        if self.commands:
            # Ours is the only permission profile, network policy and shell environment, and
            # nothing else is writable (--add-dir) (#17).
            flags |= _CODEX_COMMAND_FLAGS
            keys |= _CODEX_COMMAND_KEYS
        out = _drop_bool_flags(_strip_flags(self.extra, flags, keys), _CODEX_SANDBOX_BOOL_FLAGS)
        if self.commands:  # ours, once (codex rejects it twice); and no shell snapshot (#17)
            out = _drop_codex_feature(_drop_bool_flags(out, {"--ignore-user-config"}), "shell_snapshot")
        for feature in CODEX_FEATURES_OFF:
            out = _drop_codex_feature(out, feature)
        return out

    def invocation(self, prompt, resume_id, cwd, add_dirs):
        # `apps` (on by default in 0.171.0) adds a codex_apps MCP server that `codex mcp list`
        # doesn't show and that the read-only sandbox doesn't cover: live probe 2026-11-23, it
        # offered plugin management, site publishing and more.  Web search is codex's hosted
        # tool (search and open_page, run by OpenAI), on by default ("cached" in a read-only
        # sandbox); off sets web_search="disabled" (issue #46).
        _codex_project_check(cwd)
        # --ignore-rules: no execpolicy .rules file loads.  In a trusted project codex reads the
        # checkout's .codex/rules/*.rules, and an `allow` rule there runs a matching command
        # outside the read-only sandbox (live probe, codex 0.172.0, 2026-11-24: a project rule
        # allowing `touch` let the turn create a file the sandbox otherwise blocks; #98).  Your
        # own rules don't load either: a peer turn runs nothing outside the sandbox.
        common = ["--json", "--skip-git-repo-check", "--ignore-rules"]
        if self.commands:
            # No layer of ~/.codex/config.toml (profiles, proxy, environment policy, providers,
            # project trust) can widen a turn that runs commands; auth still comes from CODEX_HOME.
            common.append("--ignore-user-config")
        common += self.setting_args()
        extra = self.extra_args()
        # After the configured args, since a later -c wins (a features table, or a server
        # table, merges with it or would replace an earlier dotted key).
        last = (self.command_args() if self.commands else ["-c", 'sandbox_mode="read-only"']) + [
            "-c", 'approval_policy="never"']
        for feature in CODEX_FEATURES_OFF:
            last += ["-c", f"features.{feature}=false"]
        # The read-only sandbox doesn't cover MCP side effects, so switch every server off.
        for name in self.mcp_servers(cwd):
            # `-c` takes a dotted path with bare keys: a quoted key names a *different*
            # server ("invalid transport"), and a dot can't be expressed at all.  A
            # server we can't switch off fails the turn rather than staying live.
            if not _CODEX_KEY.fullmatch(name):
                raise PeerSetupError(f"can't switch off codex MCP server {name!r} for a read-only turn "
                                     "(its name can't be written in a `-c` override)")
            last += ["-c", f"mcp_servers.{name}.enabled=false"]
        # The mode is pinned: agent-bus's switch, not ~/.codex/config.toml, decides, so the
        # preamble never offers a tool codex dropped.  A mode in peers.codex.args is kept while
        # search is on (one that disables it turns self.web_search off).
        if not self.web_search:
            last += ["-c", 'web_search="disabled"']
        elif not any(_config_key(o) == "web_search" for o in _codex_overrides(extra)):
            last += ["-c", 'web_search="cached"']
        # ...but before a `--`, after which everything is positional.
        cut = _codex_options_end(extra)
        extra = extra[:cut] + last + extra[cut:]
        # A profile goes before `exec`: `exec resume` rejects --profile (codex 0.171.0).
        profile, extra = _codex_split_profile(extra)
        if resume_id:
            # A resumed session runs where it ran before unless told otherwise (codex 0.173.0,
            # checked against a local model stub, 2026-12-03), and that directory may be gone (an
            # earlier writable copy, or another head's snapshot): name this turn's (#17).
            argv = [self.command, *profile, "exec", "-C", cwd, "resume", *common, *extra, resume_id, "-"]
        else:
            argv = [self.command, *profile, "exec", *common, "-C", cwd, *extra, "-"]
        return Invocation(argv=argv, stdin=self.headless + prompt, external_id=resume_id)

    def parse_line(self, obj, st, emit):
        typ = obj.get("type")
        if typ == "thread.started" and obj.get("thread_id"):
            st.external_id = obj["thread_id"]
        elif typ in ("item.started", "item.completed"):
            item = obj.get("item") or {}
            itype = item.get("type")
            if itype in _CODEX_TOOL_ITEMS:
                # Between tool calls only once none is still running: codex can run several at
                # once (#292).  An item without an id can't be tracked: its end is a boundary.
                iid = item.get("id") if isinstance(item.get("id"), str) else None
                if typ == "item.started" and iid:
                    st.tools_running.add(iid)
                elif typ == "item.completed":
                    st.tools_running.discard(iid)
                    st.boundary = not st.tools_running
            if itype == "agent_message" and typ == "item.completed":
                st.final = item.get("text", "")
                emit_text(emit, st.final)
            elif itype == "reasoning" and typ == "item.completed" and item.get("text"):
                emit("text", _short(item["text"]))
            elif itype == "command_execution" and typ == "item.started":
                emit("tool", _short(f"shell {item.get('command', '')}"))
            elif itype == "command_execution" and typ == "item.completed" and (
                    item.get("status") in ("failed", "declined")
                    or (isinstance(item.get("exit_code"), int) and item["exit_code"] != 0)):
                # A failed command (non-zero exit, or one the sandbox declined), so it doesn't
                # read like one that worked (#161).
                code = item.get("exit_code")
                emit("tool_failed", _short(f"shell {f'exit {code}' if isinstance(code, int) else item.get('status')}: "
                                           f"{item.get('command', '')}", 200))
            elif itype in ("mcp_tool_call", "file_change", "collab_tool_call") and typ == "item.completed" and \
                    item.get("status") in ("failed", "declined"):
                emit("tool_failed", _short(f"{itype} {item.get('tool') or ''} {item.get('status')}".replace("  ", " "), 200))
            elif itype == "web_search" and typ == "item.completed":
                # The started item has an empty query (codex 0.171.0); the completed one says
                # what was searched or opened.
                action = item.get("action") if isinstance(item.get("action"), dict) else {}
                emit("tool", _short(f"web_search {item.get('query') or action.get('url') or ''}".strip()))
            elif itype in ("mcp_tool_call", "file_change", "collab_tool_call") and typ == "item.started":
                emit("tool", _short(f"{itype} {item.get('query') or item.get('tool') or ''}"))
        elif typ == "turn.completed":
            st.usage = codex_usage(obj.get("usage"))
        elif typ in ("turn.failed", "error"):
            err = obj.get("error") or obj.get("message") or obj
            if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
                err = err["message"]  # turn.failed's own wording, not its JSON (#485)
            st.error = _short(err if isinstance(err, str) else json.dumps(err, ensure_ascii=False), 800)

    def usage_limits(self, st):
        # `codex exec --json` streams no rate-limit info, but the session's rollout file has
        # it: each token_count event carries rate_limits.primary/secondary = {used_percent,
        # window_minutes, resets_at} (codex 0.171.0, live probe 2026-11-23;
        # tests/data/rollouts/codex-token-count.jsonl, scrubbed).
        path = codex_rollout(st.external_id, self.home) if st.external_id else None
        if not path:
            return None
        # Only what this turn appended: a resumed session's file already holds earlier
        # turns', so without a matching snapshot from before it ran there's no telling.
        if st.resumed:
            if not st.rollout or st.rollout[0] != path:
                return None
            offset = st.rollout[1]
        else:
            offset = 0  # a new session's file is new
        found = codex_rate_limits(path, offset)
        if not found:
            return None
        rl, seen = found
        out = []
        for name in ("primary", "secondary"):
            w = rl.get(name)
            if isinstance(w, dict):
                used = w.get("used_percent")
                out.append(_limit(name, used / 100 if isinstance(used, (int, float)) and not isinstance(used, bool)
                                  else None, w.get("window_minutes"), w.get("resets_at")))
        return [{**w, "observed_at": seen, "account": True} for w in out if w] or None

    def command_args(self) -> list[str]:
        """The permission profile of a turn that runs commands (#17), checked with `codex sandbox`
        and with `codex exec` against a local model stub (codex 0.173.0, 2026-12-03): the whole
        filesystem readable except ``credential_paths``, writes only in the copy (not /tmp, not
        $TMPDIR, not the checkout), and with network on, the managed proxy for any public host:
        loopback, private and link-local addresses get 403, and a direct connection that skips
        the proxy fails.  Commands get codex's core environment variables and the headless-peer
        guard, and no login shell (a profile could export a credential).  The turn ignores
        ~/.codex/config.toml (``--ignore-user-config``, see ``invocation``), so no layer of it
        can widen the profile, the proxy or the environment."""
        c = self.commands or {}
        p = CODEX_PROFILE
        env = {**os.environ, **self.child_env()}  # the turn's CODEX_HOME, HOME and the rest
        fs: dict[str, str | int] = {":root": "read"}
        depth = 0
        for path in credential_paths(env, extra=self.slot_masks(c.get("slot")), also=self.other_envs()):
            if not _GLOB_CHARS.search(path):
                fs[path] = "none"
                continue
            # Codex reads a path with a glob character as a pattern (codex 0.173.0), so it goes in
            # escaped, or the turn is refused: the bare path might mask other paths, not this one.
            glob = _codex_glob_mask(path)
            if glob is None:
                raise PeerSetupError(
                    "PEER_SETUP: a credential path to hide from the reviewer's commands has *, ?, [ or ] in it, "
                    "and Codex can't mask it exactly (a directory, for one: see the README); refusing to run the "
                    "turn. Rename it, or turn peer_commands off for this repo.")
            fs[glob[0]] = "none"
            depth = max(depth, glob[1])
        if depth:
            # Codex walks each pattern's directory when a command starts, without a limit unless
            # this sets one: deep enough to reach every masked file, and no deeper.
            fs["glob_scan_max_depth"] = depth
        # By its real location, as the masks are: a symlinked XDG_STATE_HOME would otherwise put
        # the grant and the work root's mask on unrelated paths (#17).
        fs[os.path.realpath(c["copy"])] = "write"
        args = ["-c", f'default_permissions="{p}"', "-c", f"permissions.{p}.filesystem={_toml_table(fs)}"]
        if c.get("network"):
            args += ["-c", f"permissions.{p}.network.enabled=true", "-c", "features.network_proxy.enabled=true",
                     "-c", "features.network_proxy.allow_local_binding=false",
                     "-c", f'permissions.{p}.network.domains={{"*"="allow"}}']
        else:
            args += ["-c", f"permissions.{p}.network.enabled=false"]
        # No shell startup file runs (one could export a credential): codex's shell snapshot,
        # which sources ~/.bashrc and the like into every command (codex 0.173.0, stub run
        # 2026-12-03), is off; zsh reads $ZDOTDIR/.zshenv (here a path inside the masked work
        # root, which never exists), bash -c reads $BASH_ENV and sh $ENV (empty: none); and the
        # files themselves are masked (credential_paths).
        # And SHLVL=1 (#319): bash -c with a socket on stdin (codex's commands, live run
        # 2026-12-11) and SHLVL unset takes itself for an rshd/sshd command and reads the system
        # and user bashrc, whose /etc/profile resets PATH (NixOS); counted as a nested shell, it
        # reads neither.
        guard = {"AGENT_BUS_PEER": str(c.get("tag") or "1"), "GIT_TERMINAL_PROMPT": "0",
                 "ZDOTDIR": c["copy"] + ".no-startup-files", "BASH_ENV": "", "ENV": "", "SHLVL": "1"}
        if c.get("path"):
            guard["PATH"] = c["path"]
        if c.get("network"):
            # A test's own server on the commands' loopback, reached directly (#356): codex sets
            # NO_PROXY empty after applying shell_environment_policy (so setting it there does
            # nothing), and one proxied request to a local address fails the whole command and
            # replaces its output (#353).  So the commands' one startup file is agent-bus's own,
            # read-only, setting NO_PROXY to loopback names only (codex-cli 0.175.0, live
            # 2026-12-12): a test's own server is reached directly, in the commands' own network
            # namespace, where the host's loopback is not; every other request still goes through
            # the proxy, which still refuses local and private addresses.  Not
            # features.network_proxy.allow_local_binding=true: codex then sets that NO_PROXY, but
            # its proxy also lets a request reach the host's own 127.0.0.1 (a listener there
            # answered through it).
            guard["BASH_ENV"], guard["ZDOTDIR"] = peer_shell_startup()
        # A review copy's own temporary directory (#374): /tmp and the CLI's $TMPDIR aren't
        # writable for the commands, and a test's subprocess then finds no temporary directory.
        # In the copy (``snapshot.work_copy`` makes it), so the profile's one write grant covers
        # it.  Named here as PEER_TMP_ENV, and exported as TMPDIR, TMP and TEMP by the same
        # startup file, in the confined shell.  Never TMPDIR in this table: codex's sandbox
        # launcher takes its own TMPDIR from it and keeps its registry of mount targets there
        # (codex-cli 0.177.3, live 2026-12-13: with TMPDIR set here it made
        # codex-bwrap-synthetic-mount-targets-<uid> in the copy, where the commands can write;
        # it is otherwise in /tmp, where they can't).  Not a change workspace, whose every file
        # is the change.
        tmp = None if c.get("writable") else snapshot.copy_tmp(os.path.realpath(c["copy"]), make=False)
        if tmp:
            guard["BASH_ENV"], guard["ZDOTDIR"] = peer_shell_startup()
            guard[PEER_TMP_ENV] = tmp
        if c.get("writable"):
            guard["BASH_ENV"], guard["ZDOTDIR"] = writable_shell_startup()
        return args + ["-c", "allow_login_shell=false", "-c", "features.shell_snapshot=false",
                       "-c", 'shell_environment_policy.inherit="core"',
                       "-c", f"shell_environment_policy.set={_toml_table(guard)}"]

    # Why a bwrap can't be pinned for Codex (``bwrap_guard`` returned None).
    GUARD_WHY = ("can't be pinned (not a plain ELF executable, or setuid, setgid or with file capabilities, or its "
                 "copy can't run in agent-bus's state directory)")

    def pinned_bwrap(self) -> tuple[str | None, launcher.Found]:
        """(the guard directory, what it holds a copy of) for this participant's command turns
        (#378, t-971591 P4): the first of ``launcher.candidates`` (the configured ``bwrap_path``;
        else a fixed system place, then Codex's own bundled one) that a guard can hold
        (``bwrap_guard``) and whose copy there Codex would run when it finds it
        (``launcher.codex_takes``, asked of the copy itself: one that worked where it was may
        not where it is now, say for a library it finds beside itself, codex-1 on #389),
        so the launcher that runs is the one fingerprinted, whatever PATH this worker was
        started with.  The guard returned is the very one that was tried.  (None, why) when
        there is none: no command turns."""
        ident = cli_identity(self.command, self.launch_dir or self.repo or "/")
        tried: dict[str, str] = {}

        def usable(real: str) -> str | None:
            guard = bwrap_guard(real)
            if guard is None:
                return self.GUARD_WHY
            why = launcher.codex_takes(os.path.join(guard, "bwrap"))
            if why is None:
                tried[real] = guard
            return f"{why} (as copied to {guard})" if why else None
        found = launcher.find(self.config, usable, codex_exe=ident[0] if ident else None)
        return (tried[found.path] if found.path else None), found

    def commands_unavailable(self) -> str | None:
        """Why this participant's review turns can't run commands here, or None.  On Linux Codex
        sandboxes them with a bwrap it looks up on PATH before confinement, so one must be
        pinned first on that PATH (``pinned_bwrap``); elsewhere (macOS: Seatbelt) nothing is
        looked up."""
        if not launcher.supported():
            return None
        guard, found = self.pinned_bwrap()
        return None if guard else f"{found.why}: {launcher.remedy(self.participant)}"

    def commands_path(self, dirs: list[str]) -> str | None:
        """The PATH of every command turn (#319, #378): ``<guard>:<dirs>:<the CLI's PATH>``, set
        in ``shell_environment_policy``, with ``dirs`` the repo's usable ``review_path`` (none: just
        the guard first).  Codex's sandbox launcher
        looks up ``bwrap`` on that PATH before confinement (codex-linux-sandbox, codex 0.175.0:
        a decoy bwrap there ran unconfined; strace showed no other lookup on it before
        confinement), so ``<guard>`` comes first: a directory of agent-bus's holding only a copy
        of the bwrap agent-bus picked (``pinned_bwrap``), and the launcher runs that one
        whatever the directories, or the PATH this worker inherited, hold.  None: no bwrap to
        pin (off Linux, where Codex uses none and ``dirs`` go in the prompt's prefix, #307; on
        Linux the turn runs no commands, ``commands_unavailable``).
        Relative and empty PATH entries are left out, here and so in the commands' PATH: they
        would resolve in the reviewed copy.  The worker works this out once for a reviewer and
        passes it in ``commands["path"]`` (codex-4 of #320: the prompt and the turn agree)."""
        if not launcher.supported():
            return None
        guard = self.pinned_bwrap()[0]
        if guard is None:
            return None
        return os.pathsep.join(dict.fromkeys([guard, *dirs, *self.cli_path()]))

    @staticmethod
    def slot_masks(own: str | None) -> tuple[str, ...]:
        """The read slots a command turn may not read (#17, t-a588ce): every one but its job's
        own, each by exact path, so a copy another job puts there during the turn stays hidden
        too (the slots are made first, and never removed); without one of its own, all of them."""
        try:
            snapshot.make_slots()
        except OSError:
            pass  # masked by path all the same
        if own is None:
            return (snapshot.slot_top(),)
        return tuple(p for p in snapshot.slot_paths() if p != own)

    def other_envs(self) -> tuple[dict[str, str], ...]:
        """Every configured participant's environment as its turns get it (its ``env`` and
        ``codex_home``): its credential stores are masked from this turn's commands too."""
        return participant_envs(self.config)

    def model_auth_keep(self) -> tuple[str, ...]:
        """codex's own key variables, and any a provider in ``peers.codex.args`` names with
        ``env_key`` (the turn reads no config.toml, so only those can define one)."""
        keys = list(self.model_auth_env)
        for o in _codex_overrides(self.extra):
            key = _config_key(o)
            value = _codex_value(o) if "=" in o else None
            if key.endswith(".env_key") and isinstance(value, str):
                keys.append(value)
            elif isinstance(value, dict):
                todo = [value]
                while todo:
                    d = todo.pop()
                    for k, v in d.items():
                        if k == "env_key" and isinstance(v, str):
                            keys.append(v)
                        elif isinstance(v, dict):
                            todo.append(v)
        return tuple(dict.fromkeys(keys))

    def isolation_request(self):
        if self.commands:
            return {"write": ["--ignore-rules", "--ignore-user-config", f'-c default_permissions="{CODEX_PROFILE}"',
                              '-c approval_policy="never"', '-c shell_environment_policy.inherit="core"'],
                    "mcp": ["-c mcp_servers.<name>.enabled=false"]}
        mcp_features = ("apps", "plugins")  # each brings MCP servers of its own
        return {"write": ["--ignore-rules", '-c sandbox_mode="read-only"', '-c approval_policy="never"',
                          *(f"-c features.{f}=false" for f in CODEX_FEATURES_OFF if f not in mcp_features)],
                "mcp": ["-c mcp_servers.<name>.enabled=false",
                        *(f"-c features.{f}=false" for f in CODEX_FEATURES_OFF if f in mcp_features)]}

    def before_run(self, st, resume_id):
        path = codex_rollout(resume_id, self.home) if resume_id else None
        if path:
            st.rollout = (path, path.stat().st_size)

    # Codex's own usage-limit and quota errors (codex-rs protocol error.rs).  Not "you've", whose
    # apostrophe is a curly one since codex 0.180.0 (#485).
    quota_patterns = (r"hit your usage limit", r"usage_limit_(?:reached|exceeded)", r"insufficient_quota",
                      r"quota exceeded\. check your plan")

    def classify(self, st, error):
        found = super().classify(st, error)
        # "... for <limit name>. Switch to another model now": one model's own limit.
        if found and re.search(r"hit your usage limit for .{1,200}?\. switch to another model", error, re.IGNORECASE):
            found["scope"] = "model"
        return found


# Where agy looks for a workspace's own customizations (agy 1.5.13's customization guide): a
# root of these names in each directory from the turn's directory up to the repository root,
# and in each added directory.
_AGY_CUSTOM_ROOTS = (".agents", ".agent", "_agents", "_agent")


def _agy_flag_values(args: list[str], flags: set[str]) -> list[str]:
    """The values of ``flags`` in an agy argv slice (``-f v`` or ``-f=v``; Go-style flags)."""
    out = []
    for i, a in enumerate(args):
        if a == "--":
            break
        if a in flags and i + 1 < len(args):
            out.append(args[i + 1])
        elif "=" in a and a.split("=", 1)[0] in flags:
            out.append(a.split("=", 1)[1])
    return out


def _agy_anchor_dirs(args: list[str], base: str) -> list[str]:
    """``args`` with each relative ``--add-dir`` value (as ``_agy_flag_values`` reads them)
    resolved from ``base``."""
    flags = {"--add-dir", "-add-dir"}
    out = list(args)
    for i, a in enumerate(args):
        if a == "--":
            break
        if a in flags and i + 1 < len(args):
            out[i + 1] = os.path.join(base, args[i + 1])
        elif "=" in a and a.split("=", 1)[0] in flags:
            flag, value = a.split("=", 1)
            out[i] = f"{flag}={os.path.join(base, value)}"
    return out


def _agy_workspace_check(dirs: list[str]) -> None:
    """Refuse a workspace that defines hooks or MCP servers agy would run.

    agy loads a workspace's ``hooks.json`` (its hooks run shell commands at session start and
    around every model call, and get the prompt on stdin), its ``mcp_config.json`` (a stdio
    server's command starts with the session) and the plugins under its ``plugins/``, from every
    workspace directory: the turn's own and every --add-dir, a review's snapshot of the head
    included.  Nothing turns them off for a session: the folder trust list doesn't gate them in
    print mode, and --settings takes no key for them (live probes, agy 1.5.13, 2026-11-24, #98).
    A hook with ``"enabled": false`` and a server with ``"disabled": true`` are fine, except in
    a plugin's ``mcp.json``: an Agent Plugins plugin (a plugin.json with the agent-plugins.org
    ``$schema``) declares its servers there, and agy ignores ``disabled`` in it (`agy plugin
    validate`, agy 1.5.21: 'server "x": "disabled" is ignored in mcp.json'), so any server in
    one counts (#54)."""
    def load(f: Path):
        try:
            text = f.read_text().strip()
            data = json.loads(text) if text else {}  # agy leaves an empty mcp_config.json
        except (OSError, UnicodeError, ValueError) as e:
            raise PeerSetupError(f"PEER_SETUP: can't read {f} to check it for Antigravity hooks and MCP servers "
                                 f"({e}); refusing to run the turn") from e
        if not isinstance(data, dict):
            raise PeerSetupError(f"PEER_SETUP: {f} isn't a JSON object, so agent-bus can't check it for "
                                 "Antigravity hooks and MCP servers; refusing to run the turn")
        return data

    def live(f: Path) -> bool:
        if not f.is_file():
            return False
        data = load(f)
        if f.name == "hooks.json":
            return any(not (isinstance(spec, dict) and spec.get("enabled") is False) for spec in data.values())
        if f.name == "mcp_config.json":
            servers = data.get("mcpServers") or {}
            return not isinstance(servers, dict) or any(
                not (isinstance(spec, dict) and spec.get("disabled") is True) for spec in servers.values())
        if f.name == "mcp.json":  # an Agent Plugins plugin's servers: "disabled" is ignored there
            return bool(data.get("mcpServers"))
        return bool(data)  # plugins.json: plugins of the workspace's own, with their hooks and servers

    found: list[Path] = []
    seen: set[Path] = set()
    for start in dirs:
        for d in _repo_dirs(start):
            for name in _AGY_CUSTOM_ROOTS:
                root = d / name
                if root in seen or not root.is_dir():
                    continue
                seen.add(root)
                try:
                    plugins = sorted(p for p in (root / "plugins").iterdir() if p.is_dir()) \
                        if (root / "plugins").is_dir() else []
                except OSError as e:
                    raise PeerSetupError(f"PEER_SETUP: can't list {root / 'plugins'} to check it for Antigravity "
                                         f"hooks and MCP servers ({e}); refusing to run the turn") from e
                files = [root / "hooks.json", root / "mcp_config.json", root / "plugins.json"]
                files += [f for p in plugins for f in (p / "hooks.json", p / "mcp_config.json", p / "mcp.json")]
                found += [f for f in files if live(f)]
    if found:
        raise PeerSetupError(
            "PEER_SETUP: this workspace defines hooks or MCP servers Antigravity would run outside a read-only "
            "turn (" + ", ".join(str(f) for f in found) + "); refusing to run the turn. Remove them, or set "
            '"enabled": false on each hook and "disabled": true on each MCP server (a plugin\'s mcp.json '
            "has no such switch: remove its servers).")


def _agy_regular(f: Path, what: str) -> bool:
    """Whether ``f`` exists (through any link) as a regular file; PeerSetupError when it exists as
    something else, which reading could hang on (a FIFO: codex-3 on PR #421) or can't use."""
    try:
        st = f.stat()
    except FileNotFoundError:
        return False
    except OSError as e:
        raise PeerSetupError(f"can't read {f} to check Antigravity's {what} ({e.strerror})") from e
    if not stat.S_ISREG(st.st_mode):
        raise PeerSetupError(f"{f} isn't a regular file, so agent-bus can't check Antigravity's {what}")
    return True


def _agy_json(f: Path, what: str) -> dict:
    """A JSON object from one of agy's config files (an empty file is {}, as agy leaves some)."""
    _agy_regular(f, what)
    try:
        text = f.read_text().strip()
        data = json.loads(text) if text else {}
    except (OSError, UnicodeError, ValueError) as e:
        raise PeerSetupError(f"can't read {f} to check Antigravity's {what} ({e})") from e
    if not isinstance(data, dict):
        raise PeerSetupError(f"{f} isn't a JSON object, so agent-bus can't check Antigravity's {what}")
    return data


def agy_plugins(base: Path) -> list[Path]:
    """The plugin folders agy loads from its config directory ``base`` ($HOME/.gemini/config):
    each folder under plugins/, but those config.json's ``plugins`` switches off
    (``{"name": {"enabled": false}}``, by its folder's name or its plugin.json's; agy 1.6.0
    enables a plugin unless it says so)."""
    plugins_dir = base / "plugins"
    if not plugins_dir.exists():
        return []
    conf = _agy_json(base / "config.json", "plugins") if (base / "config.json").exists() else {}
    switches = conf.get("plugins") if isinstance(conf.get("plugins"), dict) else {}
    try:
        found = sorted(p for p in plugins_dir.iterdir() if p.is_dir())
    except OSError as e:
        raise PeerSetupError(f"can't list {plugins_dir} to check Antigravity's plugins ({e.strerror})") from e
    off = lambda n: isinstance(switches.get(n), dict) and switches[n].get("enabled") is False  # noqa: E731
    out = []
    for p in found:
        # Switched off by its folder's name: skipped unread, with or without a plugin.json (#422).
        if off(p.name):
            continue
        if _agy_regular(p / "plugin.json", "plugins"):  # without one, agy names it by its folder
            try:
                meta = json.loads((p / "plugin.json").read_text())
                if isinstance(meta, dict) and isinstance(meta.get("name"), str) and off(meta["name"]):
                    continue
            except (OSError, UnicodeError, ValueError):
                pass
        out.append(p)
    return out


# "Work it out now" for an optional ``plugin`` argument, where None means "no plugin".
_RESOLVE = object()


def _peer_plugin_intact(d: Path, want: dict[str, str]) -> bool:
    """Whether ``d`` is a real directory (no link) holding exactly ``want``'s files, each a regular
    file with that text (``AntigravityAdapter.write_peer_plugin``)."""
    try:
        if not stat.S_ISDIR(os.lstat(d).st_mode) or sorted(os.listdir(d)) != sorted(want):
            return False
        for fname, body in want.items():
            f = d / fname
            if not stat.S_ISREG(os.lstat(f).st_mode) or f.read_text() != body:
                return False
    except (OSError, UnicodeError):
        return False
    return True


def agy_hooks(base: Path) -> list[str]:
    """The hook sources agy runs in a session that inherits the user's customizations, from its
    config directory ``base``: its own hooks.json and each loaded plugin's (``agy_plugins``),
    named as ``user`` or ``plugin <folder>``; a hook group with ``"enabled": false`` doesn't
    count.  Raises PeerSetupError for a file it can't read."""
    out = []
    for name, f in [("user", base / "hooks.json"), *((f"plugin {p.name}", p / "hooks.json") for p in agy_plugins(base))]:
        if not _agy_regular(f, "hooks"):
            continue
        data = _agy_json(f, "hooks")
        if any(not (isinstance(spec, dict) and spec.get("enabled") is False) for spec in data.values()):
            out.append(name)
    return out


# agy's read_file returns at most 800 lines or 46,080 bytes per call (live, agy 1.5.13, #126,
# #152): a part file kept well under both is read whole in one call, so the model needn't
# guess slices; a part of 810 lines needed a second, sliced read.  The bytes are counted as
# read_file returns them, each line with its number in front ("12: "): parts of 43,608 and
# 43,696 bytes on disk, 750 lines each, were reported as 47,249 and 47,337 bytes, over the cap
# and within a byte of their size with "N: " before each line (#227).  So a part's size is
# counted with AGY_LINE_PREFIX bytes more per line (enough for any line number up to
# AGY_READ_LINES), and kept under AGY_READ_CAP, which leaves headroom.
AGY_READ_CAP = 42_000
AGY_READ_LINES = 750
AGY_LINE_PREFIX = len(f"{AGY_READ_LINES}: ")
# A prompt up to this many bytes goes to agy whole.  agy cuts a user message at
# about 192,000 bytes and ends it "<truncated N bytes>": nothing in its stream or exit code says so,
# and what goes is the prompt's end (stub probes, agy 1.6.7, 2027-01-02).  ``doctor --live`` sends
# one this long and looks for its end (``turn:prompt-limit``).
AGY_WHOLE_MAX = 180_000
# A longer one's part 1, which stops short of that: so what follows it is never a few lines that
# cost a step of their own (#488, t-ec0bc2, t-1344e1).
AGY_PART1_MAX = 150_000
# The most bytes of part paths a split prompt's part 1 lists, of AGY_PART1_MAX in all.
AGY_PATHS_MAX = 16_000


def agy_read_size(text: str) -> int:
    """At least how many bytes agy's read_file returns for a file holding ``text``: its UTF-8
    bytes, plus AGY_LINE_PREFIX for each line (a last line without a line break included)."""
    return len(text.encode("utf-8", "surrogateescape")) + AGY_LINE_PREFIX * (text.count("\n") + 1)


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8", "surrogateescape"))


def _agy_text(text: str) -> str:
    """``text`` as agy reads it: each byte that isn't UTF-8 (a lone surrogate here) as U+FFFD, in a
    message and in a file alike.  That is 3 bytes of its limits, so the sizes are right only once
    this is done (codex-1 of t-41d5b4)."""
    return re.sub("[\ud800-\udfff]", "\ufffd", text)


def _cut(text: str, limit: int, lines: int | None = None, measure=_utf8_size) -> tuple[str, str]:
    """``text`` split into a head whose ``measure`` (UTF-8 bytes by default) is at most
    ``limit`` (and, given ``lines``, of at most that many lines) and the rest: at the last line
    break that fits, or mid-line (on a character boundary) for one very long line.  The head
    is never empty, so a caller cutting a whole text into pieces always gets to the end."""
    if lines is not None:
        end = -1
        for _ in range(max(lines, 1)):
            end = text.find("\n", end + 1)
            if end < 0:
                break
        if end >= 0 and end + 1 < len(text):
            head, tail = _cut(text[:end + 1], limit, measure=measure)
            return head, tail + text[end + 1:]
    size = lambda k: measure(text[:k])  # noqa: E731
    if size(len(text)) <= limit:
        return text, ""
    lo, hi = 0, min(len(text), max(limit, 0))  # a character is at least one byte
    while lo < hi:  # the most characters that fit
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if size(mid) <= limit else (lo, mid - 1)
    head = text[:max(lo, 1)]
    nl = head.rfind("\n")
    if nl > 0:
        head = head[:nl + 1]
    return head, text[len(head):]


def _agy_spill(guide: str, body: str, directory: str) -> str:
    """The message for a prompt too long for agy to take whole (#126): the guide and as
    much of the prompt as fits, as part 1, and the rest in part files under ``directory``,
    each under AGY_READ_CAP bytes as read_file counts them (agy_read_size, #227) and
    AGY_READ_LINES lines and named in order, so the reviewer reads each one whole (#152).  The
    sizes count the real notices and paths (codex-6); the number of parts is settled by
    trying again when a guess was wrong (it changes how many paths part 1 lists, and their length).
    Part 1's share only shrinks from one try to the next, so the number only grows, and the tries
    end only when it is right: a wrong one would leave the prompt's end out (codex-1 of t-737051)."""
    tag = new_uuid()
    n, share = 2, AGY_PART1_MAX
    while True:
        paths = [os.path.join(directory, f"prompt-{tag}-part{i}-of-{n}.md") for i in range(2, n + 1)]
        # Every part is named, so they can be read in one step (#442), up to AGY_PATHS_MAX bytes of
        # paths, so this stays small however many parts there are (codex-8): each part also ends by
        # naming the next.
        listed, room = [], AGY_PATHS_MAX
        for i, p in enumerate(paths, 2):
            row = f"- part {i}: {p}\n"
            room -= _utf8_size(row)
            if listed and room < 0:
                listed.append(f"- parts {i} to {n}: each part ends with the path of the next\n")
                break
            listed.append(row)
        intro = (guide + f"This prompt is too long for one message, so it is in {n} parts: part 1 is "
                 f"below, and parts 2 to {n} are the files listed here, each small enough to read whole in "
                 f"one read_file call (no StartLine or EndLine needed). Read them all, together in one "
                 f"step, before you answer, and follow the parts in order as one prompt.\n{''.join(listed)}"
                 f"\n[part 1 of {n}]\n")
        outro = f"\n[end of part 1 of {n}: continue with part 2, {paths[0]}]"
        share = min(share, AGY_PART1_MAX - _utf8_size(intro) - _utf8_size(outro))
        first, rest = _cut(body, share)
        parts: list[tuple[str, str, str]] = []
        i = 2
        while rest:
            head = f"[agent-bus prompt, part {i} of {n}]\n"
            # A path of the same length stands in for one past the guess: the count is redone.
            nxt = paths[i - 1] if i - 1 < len(paths) else paths[-1]
            more = f"\n[end of part {i} of {n}: continue with part {i + 1}, {nxt}]\n"
            last = f"\n[end of part {i} of {n}: the whole prompt has been read]\n"
            # The marker lines: the head's one, and the end marker's blank line and its own.
            # Each piece counted on its own counts at least the lines the file has.
            room = AGY_READ_CAP - agy_read_size(head) - max(agy_read_size(more), agy_read_size(last))
            text, rest = _cut(rest, room, AGY_READ_LINES - 3, measure=agy_read_size)
            parts.append((head, text, last if not rest else more))
            i += 1
        if len(parts) + 1 == n:
            break
        n = len(parts) + 1
    for path, (head, text, end) in zip(paths, parts, strict=True):
        with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(head + text + end)
    return intro + first + outro


_FEATURES: dict[tuple[str, float], tuple[str, ...]] = {}


def _server_features(command: str) -> tuple[str, ...]:
    """The features ``command self-host-info`` names (headbuild.FEATURES): which agent-bus build
    an MCP server config runs.  Cached per executable and mtime; () when it can't be asked."""
    try:
        key = (os.path.realpath(command), os.stat(command).st_mtime)
    except OSError:
        return ()
    if key not in _FEATURES:
        try:
            out = subprocess.run([command, "self-host-info"], capture_output=True, text=True, timeout=30,
                                 stdin=subprocess.DEVNULL)
            data = json.loads(out.stdout) if out.returncode == 0 else {}
            feats = data.get("features") if isinstance(data, dict) else None
            _FEATURES[key] = tuple(f for f in feats if isinstance(f, str)) if isinstance(feats, list) else ()
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return ()
    return _FEATURES[key]


class AntigravityAdapter(Adapter):
    agent = "antigravity"
    # 2: headless tool guidance in every prompt; denied actions reported as an incomplete turn.
    # 3: deny rules for commands and file writes; the guidance offers web search (issue #46).
    # 4: a custom main agent whose tool list is the whole inventory (issue #54).
    # 5: --disable-slash-commands (issue #93).
    # 6: the guidance (in --print) starts with the shared headless rules, and counters the
    # harness's agent-bus tools and file:// links (#110).
    # 7: a review turn also gets its pinned head's read-only snapshot with --add-dir, and the
    # guidance says the prompt lists its files (#111).
    # 8: the guidance says a review shows where the change's names are used, and to read long
    # files by line range (#117).
    # 9: a workspace with its own hooks, MCP servers or plugins is refused (#98).
    # 10: the shared headless rules say the final message is normally, not always, the one
    # posted (#113).
    # 11: a prompt too long for --print goes in as far as fits and continues in numbered part
    # files, each under read_file's cap (#126).
    # 12: no --mode plan: with --disable-slash-commands agy ignores it, and says so on stderr
    # (live probe, agy 1.5.13, 2026-11-25: the same declared tools, prompt size and refused
    # write either way, and search_web runs without approval).
    # 13: part files are also kept under read_file's line cap (#152), and the shared headless
    # rules say the agent-bus skills don't apply to a peer (#154).
    # 14: part files are sized as read_file counts them, line numbers included, with headroom
    # (#227).
    # 15: the guidance says naming files by path in plain text overrides the harness's rule
    # to create clickable file links (#234).
    # 16: a review turn runs in its head's full snapshot (until recipe 25), without
    # the checkout; its CLI, PATH and configured relative --add-dir still resolve from the
    # checkout (#249).  agy looks a conversation up by id in its
    # own store and takes the turn's workspace directories afresh (agy 1.5.13 logs).
    # 17: an Agent Plugins plugin's mcp.json counts as MCP servers, in the workspace and in
    # agy's own config (#54).
    # 18: the MCP check reads agy's config under the turn's HOME only, and refuses a turn with
    # AGY_CONFIG_DIR set elsewhere (#286).
    # 19: a review's debrief resumes in the thread's scratch directory, not the checkout (#294).
    # 20: a review turn in a repo with peer_commands, for a participant with offline_commands, may
    # run commands through agent-bus's run_in_copy MCP tool (#17, t-ea190e): an allow rule for it,
    # a scrubbed environment and the spec file's name; the terminal stays denied.
    # 21: #32's live check and launch gate (t-e585fd, P3; agy 1.6.0): --no-server, so a turn never
    # attaches to a shared `agy server`; a read-only turn's agent has `inheritCustomizations: false`
    # (no user or plugin hook runs, and no MCP tool is declared: stub probes 2026-12-18), and a
    # commands turn's agent, which keeps them for run_in_copy, is named apart and refused while any
    # user or plugin hook is enabled; configured args that widen a turn, and another model route in
    # its environment, refuse it.
    # 22: a commands turn's agent doesn't inherit the user's customizations either: it names one
    # plugin of agent-bus's own (``peer_plugin``: the configured agent-bus server's spec, and
    # nothing else) in its ``plugins:`` list, so agy offers that server's tools and runs no user or
    # plugin hook (stub probes, agy 1.6.0, 2026-12-18, #424); such a turn is no longer refused
    # while a hook is enabled, and its allow rule names that plugin's server.
    # 23: that plugin is kept inside the agent directory (``peer_plugin``), a workspace directory
    # of every turn: agy 1.6.1 ignores a plugin an agent names by a path outside the turn's
    # workspace directories and the global plugins directory, without an error, so the agent got
    # no call_mcp_tool and run_in_copy was an unknown tool (stub probes, agy 1.6.0 and 1.6.1,
    # 2026-12-19, #427).
    # 24: a read-only review turn that holds a search grant runs as an agent of its own that names
    # the same plugin, with an allow rule for agent-bus's search_head alone (headsearch.py,
    # t-29d3ba): the server such a turn starts has that one tool.  Every other read-only turn (a
    # discussion's, a debrief's, a review's where search isn't available) keeps the plugin-free
    # agent.
    # 25: a turn starts in the thread's scratch directory, and its workspace is that and the agent
    # directory alone; the copy of the head, the checkout and any other directory it may read are
    # allow rules (``read_grants``, which says when a turn keeps the earlier layout).  agy's
    # system prompt opens with the working directory and the workspace directories, ahead of the conversation, so a review's new copy on each pass, and a
    # debrief's move to scratch, left nothing of a resumed conversation's prompt cached (#442: of
    # the resumed turns whose agy log is kept, 119 of 119 whose directories changed had no cached
    # input on their first call, 33 of the 35 whose directories stayed had).
    # 26: a debrief keeps the profile of its peer's last turn, commands or search, with a grant
    # path that names no grant (``NO_GRANT``, ``Worker.run_kept``).  agy keeps the plugin a
    # conversation began with whichever agent resumes it, and its system prompt lists that
    # server's tools near the start: run_in_copy alone on a pass, but agent-bus's usual 13 on the
    # plain profile a debrief had, whose server saw no grant (stub probe, agy 1.6.4, 2026-12-28;
    # nothing else in the prompt or the declared tools differed), so a debrief had nothing cached.
    # 27: with web search on, a turn may open web pages through agent-bus's open_page (openpage.py,
    # #462): a tool of the same plugin's server, beside search_head or run_in_copy, or alone on a
    # turn that had no plugin before (the "pages" mode).  agy 1.6.4 has a page tool of its own in
    # its registry, read_url_content, but never declares it to the model, even to an agent that
    # lists it and with read_url(*) allowed: a call answers "unknown tool" (stub and real sign-in
    # probes, 2026-12-28).
    # 28: the prompt goes in on stdin (--input-format stream-json), not as --print's value: up to
    # AGY_WHOLE_MAX bytes of it whole, where one argument holds 131,071 on Linux (#488, t-1344e1).
    recipe = "28"
    snapshot_cwd = True
    # agy looks a conversation up by id in its own store and takes the turn's directories afresh
    # (recipe note 16; #344).
    resumes_elsewhere = True
    # agy 1.5.27 (live probes, 2026-12-11, #294): a resumed conversation's "Active Workspaces"
    # is the sorted union of every turn's working and added directories.  A review pass in the
    # snapshot listed the agent directory, scratch and snapshot only; resuming it in the
    # checkout, as debriefs did, added the checkout, and resuming it in a new head's copy kept
    # the earlier head's.  The model then reads the whole list as this turn's.  Since
    # recipe 25 a turn adds neither, so the list stays the same.
    keeps_workspaces = True
    # agy 1.5.13 declares search_web (Google-grounded search, run server side) but no page
    # fetch (nor does 1.6.4: recipe note 27), so agent-bus opens pages for it.
    # `search_web(*)` and `read_url(*)` deny rules are ignored, but a custom
    # agent's `tools` list removes it (live probes, 2026-11-23): see peer_agent.
    web_tools = "search, and pages through agent-bus's open_page"
    # The tools a headless turn's agent gets.  Without the agent, agy also declares write_file,
    # edit_file, run_command, ask_question, define_subagent, invoke_subagent,
    # manage_subagents, send_message, schedule, run_workflow and swarm (agy 1.5.13, live
    # probes 2026-11-23).  The deny rules stop the writes and commands, and a sub-agent
    # inherits them (a probe's sub-agent got "Matches user-configured deny rule" for
    # write_file), but no rule covers the orchestration tools, and they act outside the turn:
    # invoke_subagent with a "branch" workspace created a branch and a git worktree in the
    # reviewed repo (under ~/src too); swarm workers get working copies the same way;
    # schedule sets timers and cron jobs (IsDaemon ones keep firing after the task);
    # run_workflow runs a Python orchestration script.  An agent's `tools` list is the whole
    # inventory apart from manage_task (background tasks of this conversation, none of which
    # can start without run_command) and the MCP tools (agent-bus only, see check_isolation).
    # Re-checked statically for agy 1.5.21 (#54): no new model-facing tool was identified (its
    # tool sources in oneharness/internal/tools, cortex/core/tools and native_swarm are those of
    # 1.5.13 plus a tool_call_step.go helper, and the agent frontmatter keys those of 1.5.13 plus
    # inheritScopes; the declared list under the agent wasn't re-probed live).  The list leaves
    # out generate_image, ask_custom_permission, search_marketplace, manage_inbox, update_focus,
    # update_steps, finish and the swarm board tools (post_message, read_board, swarm_wait) as
    # well; and the permission rule kinds are unchanged, so a deny rule still can't remove
    # search_web.
    # agy 1.5.13's registry also has list_dir, grep_search and find_by_name (an agent may list
    # them), but no mode declares them to the model (live probes 2026-11-24,
    # issues #93 and #117: listed in the agent's tools, the model still sees only read_file;
    # unchanged on agy 1.5.21, live probe 2026-12-04, and on agy 1.6.1, live probe 2026-12-19,
    # where the model was declared read_file and manage_task alone, #232);
    # search would need run_command, which stays denied.  So agent-bus searches for it: a
    # review prompt shows where the names the change touches are used (usages.py).
    agent_tools = ("read_file",)
    lists_files = False
    # agy's own --sandbox passes its whole environment (tokens included) to the commands it runs,
    # leaves the host /tmp and every workspace directory writable, and is the only thing between
    # them and agy's own token, state and local server (live probes, agy 1.5.27, 2026-12-11,
    # t-ea190e).  So its commands never run there: agent-bus runs them (broker.py), when the
    # human opts in (offline_commands), through the run_in_copy tool of its MCP server.
    runs_commands = True
    brokered = True
    # The broker's tool, as agy's permission rules name an MCP tool: mcp(<server>/<tool>), where a
    # plugin's server is named <plugin>_<server> (live probe, agy 1.5.27, 2026-12-11: the rule
    # mcp(agent-bus/run_in_copy) left a call to agent-bus's plugin server auto-denied, and
    # mcp(agent-bus_agent-bus/run_in_copy) let it run).  ``broker_rules`` names the server of
    # agent-bus's own plugin, the one a commands turn's agent names (``peer_plugin``, recipe 22).
    broker_tool = "run_in_copy"
    # The one tool of a search turn's server (headsearch.py), named in its allow rule the same way.
    search_tool = headsearch.TOOL
    page_tool = openpage.TOOL
    web_tool_names = ("search_web",)
    # Session-only permission rules (Deny wins over any Allow or Ask, in agy's own settings
    # too).  Without them a command is auto-denied as needing approval and the turn ends with
    # no reply; with them it is a tool error the model answers past.  write_file also covers
    # edit_file, and agy otherwise allows workspace writes under the system temp directory
    # without asking (live probes, agy 1.5.13, 2026-11-23).  execute_url is the browser subagent.
    deny_rules = ("command(*)", "write_file(*)", "execute_url(*)")
    known_events = frozenset({"init", "step_update", "result"})
    # Its stream-json input runs a message sent mid-turn as a turn of its own, after the running
    # one; a conversation stopped after a tool call and resumed with --conversation kept its
    # context and answered the check-in (agy 1.5.21, live probes 2026-12-07,
    # docs/mid-turn-check-ins.md).
    checkin_mode = "resume"

    def event_type(self, obj):
        t = obj.get("event")
        return t if isinstance(t, str) else None
    default_command = cfg.AGENT_INFO["antigravity"]["cli"]

    quota_patterns = _AGY_QUOTA

    def check_isolation(self, waivable: bool = True) -> None:
        """agy has no per-session switch for MCP servers, so refuse to run a peer while
        any server other than agent-bus (which refuses peers itself) is configured,
        unless config sets peers.antigravity.allow_mcp (``waivable``: the launch gate's own
        reading ignores it, t-e585fd)."""
        if waivable and self.config.launch(self.participant).get("allow_mcp"):
            return
        base = self.config.peers.get(self.agent) if isinstance(self.config.peers.get(self.agent), dict) else {}
        if (self.command != os.path.expanduser(base.get("command", self.default_command))
                or self.extra != list(base.get("args", []))
                or self.config.peer_env(self.participant) != (base.get("env") or {})):
            # A participant with its own command or args (say, a wrapper or flag for another
            # account) may run agy with another config directory, which this check can't see (#43).
            raise PeerSetupError(
                f"{self.participant} runs Antigravity with its own command, args or env, so agent-bus can't check "
                f"which MCP servers it loads; set participants.{self.participant}.allow_mcp = true to run it "
                "anyway")
        # Where the child will look: $HOME/.gemini/config, with HOME from its own env first
        # (#36).  agy has no variable for that directory: AGY_CONFIG_DIR isn't in its binary
        # and doesn't move it (agy 1.5.13 and 1.5.21, #286).  A relative HOME would be resolved
        # from the turn's working directory, which this check can't stand in for, and the child
        # doesn't expand ~ in it, so neither does this check.
        home = self.config.effective_env(self.participant, "HOME")
        home = str(Path.home()) if home is None else home
        if not os.path.isabs(home):
            raise PeerSetupError("HOME must be an absolute path for agent-bus to check Antigravity's MCP servers")
        base = Path(home) / ".gemini" / "config"
        # agy ignores AGY_CONFIG_DIR, but a configured launcher may not (codex-1 on #286): set to
        # anywhere else, the turn could load a config this check can't see, so it fails closed.
        named = self.config.effective_env(self.participant, "AGY_CONFIG_DIR")
        if named and named != str(base):  # empty is unset, as a shell ${VAR:-...} reads it
            raise PeerSetupError(
                f"AGY_CONFIG_DIR is set to {named!r}: agy itself ignores it and reads {base}, which agent-bus "
                "checks, but a launcher could use it to load MCP servers agent-bus can't see. Unset it, or set "
                "peers.antigravity.allow_mcp = true to accept that.")
        # An Agent Plugins plugin declares its servers in mcp.json, where agy ignores "disabled"
        # (`agy plugin validate`, agy 1.5.21; #54).  Every server there counts, one keyed
        # `agent-bus` too: the shipped agent-bus plugin uses mcp_config.json, so such a key in
        # mcp.json is another plugin's server.
        files = [base / "mcp_config.json", *sorted(base.glob("plugins/*/mcp_config.json")),
                 *sorted(base.glob("plugins/*/mcp.json"))]
        live = []
        for f in files:
            if not _agy_regular(f, "MCP servers"):  # a FIFO would hang the read (codex-3 on PR #421)
                continue
            try:
                text = f.read_text().strip()
                servers = (json.loads(text).get("mcpServers") or {}) if text else {}  # agy leaves it empty
            except (OSError, UnicodeError, json.JSONDecodeError, AttributeError) as e:  # not UTF-8: #265
                raise PeerSetupError(f"can't read {f} to check Antigravity's MCP servers: {e}") from e
            if not isinstance(servers, dict):
                raise PeerSetupError(f"{f} has an `mcpServers` that isn't an object, so agent-bus can't check "
                                     "Antigravity's MCP servers")
            live += [n for n, spec in servers.items()
                     if f.name == "mcp.json" or (n != "agent-bus" and not (isinstance(spec, dict)
                                                                           and spec.get("disabled")))]
        if live:
            raise PeerSetupError(
                f"Antigravity has MCP servers configured ({', '.join(sorted(live))}) that a headless peer "
                "can't be isolated from. Remove them, or set peers.antigravity.allow_mcp = true to accept that.")

    def commands_unavailable(self) -> str | None:
        """Why this participant's review turns can't run commands through agent-bus (#17,
        t-ea190e): the human hasn't opted in (``offline_commands``), the host can't run the
        sandbox (``broker.unavailable``), or the agent-bus MCP server agy loads is missing or a
        build without the run_in_copy tool."""
        if not self.config.offline_commands(self.participant):
            return f"peers.{self.agent}.offline_commands is not set for {self.participant}"
        why = broker.unavailable(self.config, participant=self.participant)
        if why:
            return why
        server = self.agent_bus_server()
        if server is None:
            return "Antigravity's MCP config has no agent-bus server to run the commands"
        features = _server_features(server)
        if "agy_commands" not in features:
            return ("the agent-bus MCP server Antigravity loads is a build without run_in_copy "
                    "(update the installed agent-bus)")
        if "bwrap_lookup" not in features:
            # It would ignore the bwrap this turn is granted and run whatever its own PATH
            # holds (codex-2 on #389): agy starts its installed server, not this build's.
            return ("the agent-bus MCP server Antigravity loads is a build that picks the sandbox's bwrap from "
                    "its PATH, not the one a turn is granted (update the installed agent-bus)")
        return None

    def search_unavailable(self) -> str | None:
        """Why this participant's read-only review turns can't search their head through
        agent-bus (t-29d3ba), or None: the agent-bus MCP server agy loads is missing, or a build
        without the search_head tool (``headsearch.FEATURE``).  Such a turn stays on the
        plugin-free read-only profile.  (Whether a review's repository can be searched is the
        worker's to say: ``headsearch.unavailable``.)"""
        server = self.agent_bus_server()
        if server is None:
            return "Antigravity's MCP config has no agent-bus server to search through"
        if headsearch.FEATURE not in _server_features(server):
            return ("the agent-bus MCP server Antigravity loads is a build without search_head "
                    "(update the installed agent-bus)")
        return self._unbindable(server, "search")

    @staticmethod
    def _unbindable(server: str, what: str) -> str | None:
        """Why a launch couldn't be shown to run exactly the file its gate hashed (codex-1 on PR
        #437), or None."""
        why = headsearch.unbound(os.path.realpath(server))
        return why and ("the agent-bus MCP server Antigravity loads could be replaced between its check and its "
                        f"start ({why}): {what} needs it installed where this user's processes can't change it, "
                        "such as a read-only /nix/store")

    def pages_unavailable(self) -> str | None:
        """Why this participant's turns can't open web pages through agent-bus (#462), or None: web
        search is off, or the agent-bus MCP server agy loads is missing, a build without open_page
        (``openpage.FEATURE``), or, but on a commands turn (whose launch has rules of its own), one
        that can't be bound to what was checked."""
        if not self.web_search:
            return "web search is off for it"
        if self.pageless:
            return "this launch goes without it"
        server = self.agent_bus_server()
        if server is None:
            return "Antigravity's MCP config has no agent-bus server to open pages through"
        if openpage.FEATURE not in _server_features(server):
            return ("the agent-bus MCP server Antigravity loads is a build without open_page "
                    "(update the installed agent-bus)")
        return None if self.commands else self._unbindable(server, "opening pages")

    def pages_offered(self) -> bool:
        return self.pages_unavailable() is None

    @property
    def plugged(self) -> bool:
        """Whether the turn's agent names agent-bus's own plugin: a commands turn's (run_in_copy),
        a search turn's (search_head) and one's that may open pages (open_page)."""
        return bool(self.commands or self.search or self.paged)

    @property
    def bus_tools(self) -> list[str]:
        """The tools of agent-bus's plugin the turn is offered."""
        return ([self.broker_tool] if self.commands else [self.search_tool] if self.search else []) + (
            [self.page_tool] if self.paged else [])

    @property
    def grantless(self) -> bool:
        """Whether this is a turn that keeps its conversation's last profile without its tools (a
        debrief, recipe 26): those of agent-bus's plugin are listed, and refuse every call."""
        return (self.commands or self.search or (self.pages if self.paged else None) or {}).get("spec") == NO_GRANT

    def agent_bus_server(self) -> str | None:
        """The command of the agent-bus MCP server agy loads (its config under the turn's HOME,
        a plugin's ``mcp_config.json`` included, as ``check_isolation`` reads it), or None."""
        found = self._agent_bus_server()
        return found[0] if found else None

    def _agent_bus_server(self) -> tuple[str, list[str]] | None:
        """(command, the names agy gives that server) of the agent-bus MCP server agy loads: in the
        global config, "agent-bus"; in a plugin's, "<plugin>_agent-bus" (by its plugin.json name,
        and by its directory's if that differs).  The first of ``agent_bus_servers``."""
        found = [x for x in self.agent_bus_servers() if not x.get("problem")]
        return (found[0]["command"], found[0]["names"]) if found else None

    def agent_bus_servers(self) -> list[dict]:
        """Every enabled agent-bus MCP server entry agy would load from the turn's HOME (its global
        mcp_config.json, then each loaded plugin's, ``agy_plugins``), in the order
        ``_agent_bus_server`` picks from: {"source" (the file), "command", "names", "spec", and
        "problem" when it can't be used or accounted for (no absolute command: another transport,
        or a relative one)}.  More than one makes which one a commands turn goes through ambiguous
        (codex-4 on PR #421).  A config that can't be read gives none (check_isolation says why)."""
        home = self.config.effective_env(self.participant, "HOME")
        home = str(Path.home()) if home is None else home
        if not os.path.isabs(home):
            return []
        base = Path(home) / ".gemini" / "config"
        try:
            plugins = agy_plugins(base)
        except PeerSetupError:
            return []
        out = []
        for f in [base / "mcp_config.json", *(p / "mcp_config.json" for p in plugins)]:
            try:
                if not _agy_regular(f, "MCP servers"):
                    continue
                text = f.read_text().strip()
                servers = (json.loads(text).get("mcpServers") or {}) if text else {}
            except (PeerSetupError, OSError, UnicodeError, ValueError, AttributeError):
                continue
            spec = servers.get("agent-bus") if isinstance(servers, dict) else None
            if isinstance(spec, dict) and not spec.get("disabled") and not (
                    isinstance(spec.get("command"), str) and os.path.isabs(spec["command"])):
                out.append({"source": str(f), "command": None, "names": [], "spec": spec,
                            "problem": "its agent-bus MCP server has no absolute command"})
                continue
            if (isinstance(spec, dict) and not spec.get("disabled") and isinstance(spec.get("command"), str)
                    and os.path.isabs(spec["command"])):
                if f.parent == base:
                    names = ["agent-bus"]
                else:
                    plugins = [f.parent.name]
                    try:
                        name = json.loads((f.parent / "plugin.json").read_text()).get("name")
                        if isinstance(name, str) and name and name not in plugins:
                            plugins.insert(0, name)
                    except (OSError, UnicodeError, ValueError, AttributeError):
                        pass
                    names = [f"{p}_agent-bus" for p in plugins]
                out.append({"source": str(f), "command": spec["command"], "names": names, "spec": spec})
        return out

    def broker_path(self, launch_dir: str) -> str:
        """As the base's, or the PATH the configured agent-bus server's own ``env`` sets."""
        plugin = self.launch_plugin()
        env = json.loads(plugin[2])["mcpServers"]["agent-bus"].get("env") if plugin else None
        path = env.get("PATH") if isinstance(env, dict) else None
        return path if isinstance(path, str) and path else super().broker_path(launch_dir)

    def plugin_server(self, plugin) -> str:
        """What agy calls the MCP server of agent-bus's own plugin (``plugin``, a ``peer_plugin``;
        None: its prefix alone), in its permission rules and as call_mcp_tool's ServerName."""
        return f"{plugin[0] if plugin else self.peer_plugin_prefix}_agent-bus"

    def broker_rules(self, plugin=_RESOLVE) -> list[str]:
        """The allow rule for agent-bus's run_in_copy on the server a commands turn goes through:
        the one of agent-bus's own plugin (``plugin``, by default ``launch_plugin``), named as agy
        names a plugin's server."""
        plugin = self.launch_plugin() if plugin is _RESOLVE else plugin
        return [f"mcp({self.plugin_server(plugin)}/{self.broker_tool})"]

    def search_rules(self, plugin=_RESOLVE) -> list[str]:
        """The allow rule of a search turn: agent-bus's search_head on that same server, and no
        other tool of it."""
        plugin = self.launch_plugin() if plugin is _RESOLVE else plugin
        return [f"mcp({self.plugin_server(plugin)}/{self.search_tool})"]

    def allow_rules(self, plugin=_RESOLVE) -> list[str]:
        """The turn's allow rules: a commands turn's ``broker_rules`` or a search turn's
        ``search_rules``, and open_page's on the same server when it may open pages."""
        plugin = self.launch_plugin() if plugin is _RESOLVE and self.plugged else plugin
        rules = self.broker_rules(plugin) if self.commands else self.search_rules(plugin) if self.search else []
        return rules + ([f"mcp({self.plugin_server(plugin)}/{self.page_tool})"] if self.paged else [])

    # The plugin a commands turn's agent names (recipe 22): agent-bus's own, under its state
    # directory, named by a digest of what it holds.
    peer_plugin_prefix = "agent-bus-peer"
    # Where the plugins are kept, in the agent directory every turn adds (``peer_agent``).  agy
    # 1.6.1 loads a plugin an agent names by path only from inside a workspace directory of the
    # turn (or its global plugins directory); one elsewhere, as under agent-bus's state directory
    # before recipe 23, is ignored without an error.  Not a place agy looks for plugins by itself
    # (a workspace's ``plugins/`` and ``.agents/plugins/``): a turn whose agent doesn't name the
    # plugin, as a read-only turn's, starts no server of it (stub probes, agy 1.6.0 and 1.6.1,
    # 2026-12-19, #427).
    peer_plugin_dir = "peer-plugins"
    # The plugin the launch gate let through (``peer_plugin`` as the worker read it when the gate
    # passed, its agent checked against the gated fingerprint): the launch uses it, and refuses
    # to run when agy's config now gives another (codex-2 on PR #425).
    peer_plugin_pin: tuple[str, Path, str] | None = None

    def launch_plugin(self) -> tuple[str, Path, str] | None:
        """The plugin a commands launch names: the gate's pin, or else ``peer_plugin`` read now."""
        return self.peer_plugin_pin if self.peer_plugin_pin is not None else self.peer_plugin()

    def peer_plugin(self) -> tuple[str, Path, str] | None:
        """(name, directory, its mcp_config.json text) of the plugin a commands turn's agent names
        in its ``plugins:`` list (recipe 22): the agent-bus MCP server agy loads from the turn's
        HOME (``_agent_bus_server``'s entry, its spec as configured, ``disabled`` aside) and
        nothing else, so no hook, skill or other server.  An agent with
        ``inheritCustomizations: false`` that names such a plugin is offered call_mcp_tool for its
        server only, and runs no user or plugin hook (stub probes, agy 1.6.0, 2026-12-18, #424).
        Named by a digest of its server's spec, so participants with different HOMEs never share
        one.  It is kept under ``peer_plugin_dir`` of the agent directory (recipe 23).  None when
        agy loads no usable agent-bus server."""
        found = [x for x in self.agent_bus_servers() if not x.get("problem")]
        if not found:
            return None
        spec = {k: v for k, v in found[0]["spec"].items() if k != "disabled"}
        if (self.search or self.paged) and not self.commands and isinstance(spec.get("command"), str):
            # A search or page turn launches the executable the gate hashed, by its resolved path (codex-1
            # on PR #437): a link retargeted after the check then changes nothing about what agy
            # starts, and gives another plugin (so another agent) the next time it is read.
            spec["command"] = os.path.realpath(spec["command"])
        text = json.dumps({"mcpServers": {"agent-bus": spec}}, sort_keys=True, indent=2) + "\n"
        name = f"{self.peer_plugin_prefix}-{hashlib.sha256(text.encode()).hexdigest()[:12]}"
        return name, cfg.state_dir() / "antigravity-agent" / self.peer_plugin_dir / name, text

    def search_server(self, plugin=_RESOLVE) -> tuple[str, str] | None:
        """(path, SHA-256) of the MCP executable a search launch's plugin names (``plugin``: by
        default ``launch_plugin``), read now: the resolved path agy will start, and what is there.
        None when there is no plugin, its command isn't a resolved absolute path, the file can't
        be read, or this user's processes could replace it or its interpreter
        (``headsearch.unbound``): then nothing binds what agy starts to what was checked."""
        plugin = self.launch_plugin() if plugin is _RESOLVE else plugin
        if plugin is None:
            return None
        try:
            command = json.loads(plugin[2])["mcpServers"]["agent-bus"]["command"]
        except (ValueError, KeyError, TypeError):
            return None
        if not isinstance(command, str) or not os.path.isabs(command):
            return None
        if headsearch.unbound(command):
            return None
        ident = headsearch.exe_identity(command)
        return ident if ident and ident[0] == command else None

    def write_peer_plugin(self, plugin=_RESOLVE) -> Path | None:
        """Publish ``plugin``'s directory (by default ``launch_plugin``'s) and return it, or None
        when there is none.  An existing one counts only as a real directory (not a link) holding
        exactly its plugin.json and mcp_config.json, as regular files with the expected text;
        anything else is replaced whole: a new directory, filled beside it, renamed over it
        (t-da6567, P3).  Publishers of one plugin take turns (a lock beside it), each checking it
        again under the lock, so none moves away a directory another has just published
        (codex-1 on PR #425)."""
        import fcntl
        plugin = self.launch_plugin() if plugin is _RESOLVE else plugin
        if plugin is None:
            return None
        name, d, text = plugin
        meta = json.dumps({"name": name, "version": "1",
                           "description": "agent-bus: the MCP server of a headless peer turn that runs commands"},
                          indent=2) + "\n"
        want = {"plugin.json": meta, "mcp_config.json": text}
        if _peer_plugin_intact(d, want):
            return d
        d.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(d.parent / f".{name}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not _peer_plugin_intact(d, want):
                self._publish_peer_plugin(name, d, want)
        return d

    @staticmethod
    def _publish_peer_plugin(name: str, d: Path, want: dict[str, str]) -> None:
        """Replace ``d`` with a new directory holding ``want`` (under ``write_peer_plugin``'s lock)."""
        tmp = d.parent / f".{name}.{new_uuid()}.tmp"
        tmp.mkdir(mode=0o700)
        try:
            for fname, body in want.items():
                (tmp / fname).write_text(body)
            if os.path.islink(d) or (os.path.lexists(d) and not os.path.isdir(d)):
                os.unlink(d)
            elif os.path.lexists(d):
                old = d.parent / f".{name}.{new_uuid()}.old"
                os.rename(d, old)
                shutil.rmtree(old, ignore_errors=True)
            os.rename(tmp, d)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def workspace_dirs(self, cwd: str, add_dirs: list[str] = ()) -> list[str]:
        """The turn's workspace directories: its own, the added ones, and any in the configured
        args (``configured_args``)."""
        configured = _agy_flag_values(self.configured_args(cwd), {"--add-dir", "-add-dir"})
        return [cwd, *add_dirs, *configured]

    def configured_args(self, cwd: str) -> list[str]:
        """The configured args, with a relative --add-dir resolved as the turn passes it: from
        the checkout (``launch_dir``) when the turn runs in a review's snapshot (#249), else
        from the turn's directory, where agy runs, not the worker's."""
        return _agy_anchor_dirs(self.extra_args(), self.launch_dir or cwd)

    def peer_agent_name(self, plugin=_RESOLVE) -> str:
        """The custom agent a turn runs as: one per web mode, and a commands turn's apart (recipe
        21), since only its agent names agent-bus's plugin (recipe 22), and by that plugin's
        name, so two configurations never share one file."""
        base = f"agent-bus-peer-{'web' if self.web_search else 'noweb'}"
        if not self.plugged:
            return base
        plugin = self.launch_plugin() if plugin is _RESOLVE else plugin
        # A search turn's agent (recipe 24), and a page turn's (27), is named apart from a
        # commands turn's: the same
        # text, but each launch's fingerprint and startup check name its own.
        return f"{base}-{'commands' if self.commands else 'search' if self.search else 'pages'}" + (
            f"-{plugin[0].rsplit('-', 1)[1]}" if plugin else "")

    def plugged_agents(self) -> set[str]:
        """The agents with agent-bus's plugin that turns of this web mode run as, by the config as it
        is now: the plugin's name has a digest of its server's spec, so one that began with another
        server isn't among them (#492)."""
        names = set()
        for on in ("commands", "search", "pages"):
            ad = copy.copy(self)
            ad.commands = ad.search = ad.pages = None
            setattr(ad, on, {"spec": NO_GRANT})
            plugin = ad.peer_plugin()
            if plugin and ad.plugged:
                names.add(ad.peer_agent_name(plugin))
        return names

    def peer_agent_text(self, plugin=_RESOLVE) -> tuple[str, str]:
        """(name, the file's text) of the custom agent a turn runs as (``peer_agent``): only
        ``agent_tools`` (and search_web while web search is on).  It takes none of the user's
        customizations (``inheritCustomizations: false``, recipe 21): agy 1.6.0 then runs no user
        or plugin hook and declares no MCP tool (stub probes, 2026-12-18, t-e585fd), though a
        configured MCP server's process still starts (so check_isolation stays).  A commands
        turn's agent also names agent-bus's own plugin (``peer_plugin``, recipe 22), by its
        absolute path: agy then offers call_mcp_tool for that plugin's server alone, for
        run_in_copy, and still runs no hook (#424); so does a search turn's (recipe 24), for
        search_head, and that of one that may open pages (27), for open_page.
        ``plugin``: by default ``launch_plugin``; a
        launch resolves it once, for the name, the text, the directory and the allow rule alike."""
        tools = list(self.agent_tools) + (list(self.web_tool_names) if self.web_search else [])
        if not self.plugged:
            plugin = None
        elif plugin is _RESOLVE:
            plugin = self.launch_plugin()
        name = self.peer_agent_name(plugin)
        plugins = f"plugins: [{json.dumps(str(plugin[1]))}]\n" if plugin else ""
        text = (f"---\nname: {name}\ndescription: agent-bus headless read-only peer\nmainAgent: true\n"
                f"subagent: false\ninheritCustomizations: false\n{plugins}tools: [{', '.join(tools)}]\n---\n"
                "You are a headless, read-only peer in an agent-bus discussion or review. Follow the "
                "instructions in the user's message.\n")
        return name, text

    def user_rules(self) -> dict[str, list] | None:
        """The permission rules of the user's own agy settings by kind ("allow", "ask", "deny"),
        under the turn's HOME; None if they aren't plainly that.  agy ignores the case of these
        keys and may merge repeated ones (codex-1 on PR #454), so any other key among the rules,
        another spelling of ``permissions`` or a repeated key gives None too."""
        def once(pairs):
            if len({k.casefold() for k, _ in pairs}) != len(pairs):
                raise ValueError("a repeated key")
            return dict(pairs)
        kinds = ("allow", "ask", "deny")
        home = {**os.environ, **self.child_env()}.get("HOME") or str(Path.home())
        try:
            text = Path(home, ".gemini", "antigravity-cli", "settings.json").read_text().strip()
            settings = json.loads(text, object_pairs_hook=once) if text else {}
            if any(k.casefold() == "permissions" != k for k in settings):
                return None
            perms = settings.get("permissions") or {}
            if not perms.keys() <= set(kinds):
                return None
            rules = {k: perms.get(k) or [] for k in kinds}
        except FileNotFoundError:
            return {k: [] for k in kinds}
        except (OSError, UnicodeError, ValueError, AttributeError, TypeError):
            return None
        ok = all(isinstance(v, list) and all(isinstance(r, str) for r in v) for v in rules.values())
        return rules if ok else None

    def read_grants(self, cwd: str, add_dirs: list[str]) -> tuple[str, list[str] | None]:
        """(where agy starts, the allow rules for what the turn reads elsewhere) for a turn in
        ``cwd`` with ``add_dirs`` (recipe 25): it starts in the first added one, the thread's
        scratch directory, and each other directory is a ``read_file`` rule, so the directories
        its system prompt names stay the same from turn to turn.  Rules in the turn's settings
        replace the user's list, so the user's own come too: every one but an MCP tool's on a
        plugin-free turn, none on one that already had a list of its own (codex-2 on PR #454).

        (``cwd``, None), everything a workspace directory as before, where that would change more
        than the prompt: a path a rule can't hold as it is, or too many rules for one argument; an Ask or Deny rule of the user's for
        reads that isn't an absolute path, which agy applies inside the workspace alone (codex-1);
        a checkout that relative PATH entries can't be anchored to (``anchored``, codex-3)."""
        stay = cwd, None
        others = [d for d in dict.fromkeys([cwd, *add_dirs[1:]]) if d != add_dirs[0]] if add_dirs else []
        if not others or any(not os.path.isabs(d) or re.search(r"[()*?\[\]{},\\\x00-\x1f]", d) for d in others):
            return stay
        if self.launch_dir is None and os.pathsep in cwd:
            return stay
        user = self.user_rules()
        elsewhere = r"(read|write)_file\(/|(command|mcp|read_url|execute_url)\("  # an absolute path's, or no file's
        if user is None or any(not re.match(elsewhere, r) for r in user["ask"] + user["deny"]):
            return stay
        own = [] if self.plugged else [r for r in user["allow"] if not r.lower().startswith("mcp")]
        reads = list(dict.fromkeys([f"read_file({d})" for d in others] + own))
        return (add_dirs[0], reads) if len(json.dumps(reads)) <= MAX_ARG // 2 else stay  # one argument (codex-4)

    def deny_settings(self, plugin=_RESOLVE, reads: list[str] | None = None) -> str:
        """The turn's --settings: its deny rules, and its allow rules: ``reads``
        (``read_grants``) and agent-bus's own tools' (``allow_rules``: a headless MCP call is
        otherwise auto-denied)."""
        perms: dict[str, list[str]] = {"deny": list(self.deny_rules)}
        allow = [*(reads or ())] + (self.allow_rules(plugin) if self.plugged else [])
        if allow:
            perms["allow"] = allow
        return json.dumps({**((self.stub_route or {}).get("settings") or {}), "permissions": perms})

    def isolation_request(self):
        # No MCP switch: agy has none per session, so check_isolation refuses the turn instead.
        return {"write": ["--sandbox", "--no-server", f"--settings {self.deny_settings()}",
                          f"--agent {self.peer_agent_name()}"],
                "mcp": self.allow_rules()}

    def peer_agent(self, plugin=_RESOLVE) -> tuple[str, str]:
        """(name, directory) of the custom agent a headless turn runs as: with only
        ``agent_tools`` (and search_web while web search is on).  agy finds an agent in the
        ``.agents/agents`` of a workspace directory, so the directory goes in with --add-dir.
        It holds nothing but agent-bus's own definitions.  A same-named agent in the reviewed
        repo's .agents doesn't win over it (live probe, agy 1.5.13), and an unknown --agent
        name fails the turn ("unknown agent") rather than falling back to the default."""
        if self.plugged and plugin is _RESOLVE:
            plugin = self.launch_plugin()
        name, text = self.peer_agent_text(plugin)
        if self.plugged:
            self.write_peer_plugin(plugin)
        base = cfg.state_dir() / "antigravity-agent"
        agents = base / ".agents" / "agents"
        agents.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = agents / f"{name}.md"
        if not path.exists() or path.read_text() != text:
            tmp = agents / f".{name}.{new_uuid()}.tmp"
            tmp.write_text(text)
            os.replace(tmp, path)  # atomic: a concurrent turn reads the old or new file whole
        return name, str(base)

    # Configured args that would widen a turn or move it elsewhere (agy 1.6.0's flags): refused
    # (recipe 21), never passed.  --settings and --agent are agent-bus's own, stripped instead.
    # So are the flags agent-bus passes itself: a configured one could only undo it (Go's
    # `--sandbox=false`, codex-2 on PR #421), so it is refused too, in any form.
    widening_flags = ("--sandbox", "--no-server", "--disable-slash-commands", "--output-format",
                      "--remote-agent", "--remote-control", "--server", "--hub", "--hub-port",
                      "--dangerously-skip-permissions", "--mode", "--project", "--new-project", "--continue",
                      "-c", "--conversation", "-r", "--resume", "--prompt-interactive", "-i", "--print", "-p",
                      "--prompt", "--input-format", "--json-schema", "--log-file")
    # Variables that give a turn another model route or sign-in than Antigravity's own (agy 1.6.0
    # reads each): refused in a turn's environment (recipe 21).  The live check sets the first
    # two for its stub, and only there (``stub_route``).
    route_env = ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_API_KEY", "AGY_ADC_AUTH",
                 "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE", "CLOUD_CODE_URL", "AGY_ACCOUNT",
                 "ANTIGRAVITY_LS_ADDRESS")
    # The live check's stub as the model (doctor --live only): extra --settings keys, and the
    # variables of ``route_env`` it sets.
    stub_route: dict | None = None

    # agent-bus's own flags, stripped from the configured args (``invocation``).
    owned_flags = frozenset({"--settings", "-settings", "--agent", "-agent"})

    def widening_args(self) -> list[str]:
        """The ``widening_flags`` the configured args set (Go-style: one dash or two, ``-f v`` or
        ``-f=v``), in the sequence a turn passes (``owned_flags`` stripped), all of it: a "--"
        there may be what a stripped flag took as its value, so it ends nothing (codex-2 on PR
        #421)."""
        args = _strip_flags(self.configured_args(self.launch_dir or "/"), set(self.owned_flags))
        found = set()
        for a in args:
            flag = a.split("=", 1)[0]
            for f in self.widening_flags:
                if flag in (f, "-" + f.lstrip("-"), "--" + f.lstrip("-")):
                    found.add(f)
        return sorted(found)

    def route_vars(self) -> list[str]:
        """The variables of ``route_env`` a turn's environment would hold (the worker's own, then
        the participant's configured env), but those the live check's stub sets."""
        env = {**os.environ, **self.child_env()}
        own = set((self.stub_route or {}).get("env") or ())
        return sorted(k for k in self.route_env if env.get(k) and k not in own)

    def invocation(self, prompt, resume_id, cwd, add_dirs):
        self.check_isolation()
        _agy_workspace_check(self.workspace_dirs(cwd, add_dirs))
        widen = self.widening_args()
        if widen:
            raise PeerSetupError(f"PEER_SETUP: {self.participant}'s configured args set {', '.join(widen)}, which "
                                 "would widen an Antigravity turn or move it elsewhere; refusing to run the turn")
        route = self.route_vars()
        if route:
            raise PeerSetupError(f"PEER_SETUP: {', '.join(route)} would give the Antigravity turn another model "
                                 "route or sign-in than its own; refusing to run the turn")
        # One plugin for the whole launch (codex-2 on PR #425): the gate's pin, refused when agy's
        # config now gives another.
        plugin = self.launch_plugin() if self.plugged else None
        searching = bool((self.search or self.paged) and not self.commands)
        if searching and plugin is None:
            # A search or page turn is its plugin: without one it would run as the plugin-free agent, with
            # a grant in its environment, a launch the gate never saw.
            raise SearchUnbound("PEER_SETUP: Antigravity's config has no agent-bus MCP server for the turn's "
                                "search or pages; refusing to run the turn")
        if self.plugged and self.peer_plugin_pin is not None and self.peer_plugin() != self.peer_plugin_pin:
            raise (SearchUnbound if searching else PeerSetupError)(
                "PEER_SETUP: the agent-bus MCP server in Antigravity's config changed after the "
                "launch was checked; refusing to run the turn")
        if searching:
            # The executable the turn's grant was written for (codex-1 on PR #437): the plugin's
            # resolved path, which nothing this user runs can replace (``headsearch.unbound``),
            # holding the bytes the gate hashed.  Any other launch is never a search launch.
            server = self.search_server(plugin)
            checked = (self.search or self.pages).get("server")
            if server is None or (checked and server != tuple(checked)):
                raise SearchUnbound("PEER_SETUP: the agent-bus MCP server's executable changed after the launch "
                                    "was checked, or can't be bound to it; refusing to run the turn")
        name, agent_dir = self.peer_agent(plugin)
        start, reads = self.read_grants(cwd, add_dirs)
        if start != cwd and self.launch_dir is None:
            self.launch_dir = cwd  # a relative command or PATH entry is still found from there
        # --disable-slash-commands: in print mode, no slash command or skill expands from the
        # prompt (peer text included), and no /plan meta-prompt asks for plan and walkthrough
        # artifacts and user approval (live probe, agy 1.5.13, 2026-11-24, issue #93).  It
        # also makes --mode a no-op (agy warns), so there is none: isolation comes from the
        # agent's tool list, the deny rules and --sandbox (recipe 12).
        argv = [self.command, "--sandbox", "--no-server", "--disable-slash-commands", "--output-format",
                "stream-json", "--settings", self.deny_settings(plugin, reads),
                "--agent", name, "--add-dir", agent_dir]
        for d in add_dirs if reads is None else [start]:
            argv += ["--add-dir", d]
        if resume_id:
            argv += ["--conversation", resume_id]
        argv += self.setting_args()
        # Our --settings carries the deny rules, and our --agent the tool list: one in the
        # configured args could replace them.  agy parses flags Go-style, so a single dash works
        # as well as two (`-agent x`, `-settings=...`).
        argv += _strip_flags(self.configured_args(cwd), set(self.owned_flags))
        # Every turn, resumed or not, says which tools work unattended (recipe 2).
        if self.grantless:
            guide = ((AGY_HEADLESS if self.web_search else AGY_HEADLESS_NO_WEB)
                     + AGY_NO_GRANT.format(tools=" and ".join(self.bus_tools)))
        elif self.commands:
            guide = (AGY_HEADLESS_COMMANDS_PAGES if self.paged else
                     AGY_HEADLESS_COMMANDS if self.web_search else AGY_HEADLESS_COMMANDS_NO_WEB)
        elif self.search:  # only this profile says there is a search (t-29d3ba)
            guide = (AGY_HEADLESS_SEARCH_PAGES if self.paged else
                     AGY_HEADLESS_SEARCH if self.web_search else AGY_HEADLESS_SEARCH_NO_WEB)
        else:
            guide = AGY_HEADLESS_PAGES if self.paged else AGY_HEADLESS if self.web_search else AGY_HEADLESS_NO_WEB
        if plugin is not None and not self.grantless:
            # How to call the plugin's tools, by the server name this launch gives it (#446).
            server = self.plugin_server(plugin)
            if self.commands:
                guide += AGY_CALL_COMMANDS.format(server=server, default=broker.DEFAULT_TIMEOUT_S,
                                                  limit=broker.MAX_TIMEOUT_S)
            elif self.search:
                guide += AGY_CALL_SEARCH.format(server=server, default=headsearch.DEFAULT_HITS,
                                                limit=headsearch.MAX_HITS)
            if self.paged:
                guide += AGY_CALL_PAGES.format(server=server)
        prompt = guide + _agy_text(prompt)
        # The prompt is one message on stdin (recipe 28), on every turn, so the live check's turns
        # prove the launch each of them uses.  agy cuts a long message without a word, so one over
        # AGY_WHOLE_MAX continues in numbered part files (#126), each small enough for one
        # read_file call.
        if _utf8_size(prompt) > AGY_WHOLE_MAX:
            prompt = _agy_spill(guide, prompt[len(guide):], add_dirs[0] if add_dirs else cwd)
        argv += ["--input-format", "stream-json"]
        return Invocation(argv=argv, stdin=self.stdin_message(prompt), external_id=resume_id, cwd=start)

    def stdin_message(self, text: str) -> str:
        return json.dumps({"event": "user", "message": {"role": "user", "content": text}}) + "\n"

    def parse_line(self, obj, st, emit):
        ev = obj.get("event")
        if ev == "init":
            st.external_id = obj.get("conversation_id") or st.external_id
        elif ev == "step_update":
            su = obj.get("step_update") or {}
            st.external_id = su.get("conversation_id") or st.external_id
            kind, state, idx = su.get("step_type"), su.get("state"), su.get("step_index")
            if kind == "tool" and isinstance(idx, int):
                # A tool step ends DONE (fixtures) or ERROR (a denied run_command, agy 1.5.13
                # probe 2026-11-23).  Only one with no end state is still pending at exit.
                # A frame with no state changes nothing; an end frame that omits the tool's
                # name keeps the one its ACTIVE frame gave.
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                name = su.get("tool_name") or info.get("name")
                if state == "ACTIVE":
                    st.pending[idx] = name or st.pending.get(idx) or "tool"
                elif state:
                    prev = st.pending.pop(idx, None)
                    # The tool call ended (DONE or ERROR): between tool calls once no other one
                    # of its batch is still running (#292).
                    st.boundary = not st.pending
                    if state == "ERROR":
                        st.failed_tools.add(_safe_name(name or prev or "tool"))
                        err = info.get("error") if isinstance(info.get("error"), dict) else {}
                        why = err.get("message") or err.get("type")
                        emit("tool_failed", _short(f"{_safe_name(name or prev or 'tool')}"
                                                   + (f": {why}" if isinstance(why, str) else ""), 200))
            if kind == "agent_response":
                if su.get("text_delta"):
                    st.text_parts.append(su["text_delta"])
                    st.step_text.setdefault(idx, []).append(su["text_delta"])
                if state == "DONE":
                    # agy reports how much it thought, not what: say that much, before the
                    # text it led to.
                    usage = su.get("usage") if isinstance(su.get("usage"), dict) else {}
                    step = usage_from(usage, AGY_USAGE)
                    if step:
                        st.step_usage = {k: (st.step_usage or {}).get(k, 0) + step.get(k, 0)
                                         for k in {*(st.step_usage or {}), *step}}
                    if usage.get("thinking_tokens"):
                        secs = su.get("duration_seconds")
                        emit("thinking", f"{usage['thinking_tokens']} thinking tokens"
                             + (f" over {secs:.0f}s" if isinstance(secs, (int, float)) else ""))
                    text = "".join(st.step_text.pop(idx, []))
                    if text.strip():
                        emit_text(emit, text)
            elif state == "ACTIVE" and kind not in (None, "user_input"):
                # A long-running step can send several ACTIVE frames; report it once.
                key = ("active", idx)
                if idx is not None and key in st.step_text:
                    return
                st.step_text[key] = True
                if kind == "tool":
                    info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                    name = su.get("tool_name") or info.get("name") or "tool"
                    emit("tool", _short(f"{name} {_agy_hint(info.get('parameters'))}".strip()))
                else:
                    emit("tool", _short(str(kind)))
        elif ev == "result":
            res = obj.get("result") or {}
            st.external_id = res.get("conversation_id") or st.external_id
            # result.usage counts every turn of the conversation (num_turns says how many;
            # agy 1.5.13, live probe 2026-11-23), so this turn's share is the sum of its own
            # model steps.  Without step counts the total is this turn's only on a first turn
            # (num_turns may be missing, e.g. from an error result, so resuming decides).
            # A failed result's steps may not all have reported: leave it to run() to keep
            # the step sum as a partial count.
            whole = (usage_from(res.get("usage"), AGY_USAGE)
                     if not st.resumed and res.get("num_turns") in (None, 1) else None)
            st.usage = (st.step_usage or whole) if res.get("status") in (None, "SUCCESS") else whole
            if res.get("status") not in (None, "SUCCESS"):
                st.error = _short(f"status {res.get('status')}: {res.get('error') or ''}", 800)
            if isinstance(res.get("response"), str):
                st.final = res["response"]
            # Actions agy auto-denied because a headless turn can't ask for approval.
            denied = res.get("denied_actions")
            for d in denied if isinstance(denied, list) else []:
                # The action type only: display_name is free-form text from the CLI.
                if isinstance(d, dict) and isinstance(d.get("action"), str) and d["action"]:
                    st.denied.append(_safe_name(d["action"]))

    def incomplete(self, st):
        # agy 1.5.13 with --sandbox (live probe, 2026-11-23): a terminal command
        # needs approval, so headless it is auto-denied.  The run_command step ends ERROR,
        # the result is SUCCESS with an empty response and lists denied_actions, and agy
        # exits 0.  Names only in the diagnostic, never arguments.
        # Only a recognised result with an explicitly blank response counts: anything else
        # (no result, a response of another type) may be a changed schema, so it stays drift.
        if not isinstance(st.final, str) or st.final.strip():
            return None
        tools = f"; failed tool(s): {', '.join(sorted(st.failed_tools))}" if st.failed_tools else ""
        if st.denied:
            return (f"ended its turn without a reply after it auto-denied {len(st.denied)} action(s) that need "
                    f"approval a headless turn can't give: {', '.join(st.denied)}{tools}")
        # Every event understood, but a tool call never reached an end state.
        if st.pending and not st.unknown:
            names = sorted({_safe_name(n) for n in st.pending.values()})
            return f"ended its turn without a reply while tool call(s) were unfinished: {', '.join(names)}{tools}"
        return None  # nothing in the stream explains it: format drift


# Copilot's read-only built-in tools (copilot 1.0.108, live probes 2026-11-23): file viewing,
# search and globbing.  `--available-tools` makes these the session's whole tool set, so the
# model never sees bash, apply_patch, task (sub-agents), skill, sql, the dynamic workflows or
# any MCP server's tools.  `grep` is the name its bundled read-only agents use and `rg` the one
# the main session declared; a name the build doesn't have is ignored.
COPILOT_TOOLS = ("view", "grep", "rg", "glob")
# Copilot has no web search tool; web_fetch fetches a page from this machine.  In -p mode a
# fetch that no URL rule allows is denied, so with search on the turn also gets
# --allow-all-urls (the same reach Claude's WebFetch has).
COPILOT_WEB_TOOLS = ("web_fetch",)
# Deny rules win over every allow, --allow-all-tools and allow-all settings included.
COPILOT_DENY = ("shell", "write", "memory")
# Options a configured `peers.copilot.args` may not pass: they widen the tool set, permissions,
# MCP servers, paths or URLs (the URL ones are ours to give when web search is on), pick the
# session, mode or output format, or send the session somewhere.  Valued and valueless alike:
# each is dropped with the values after it (several take a variadic or optional value).
_COPILOT_DROP = {
    "-p", "--prompt", "-i", "--interactive", "--fleet", "--acp", "--connect",
    "--available-tools", "--excluded-tools", "--allow-tool", "--allow-all-tools", "--allow-all-paths",
    "--allow-all-urls", "--allow-url", "--allow-all", "--yolo", "--assisted-approval", "--trust-folder",
    "--additional-mcp-config", "--enable-mcp-server", "--mcp-github-auth", "--plugin-dir", "--agent",
    "--enable-all-github-mcp-tools", "--add-github-mcp-toolset", "--add-github-mcp-tool",
    "--allow-all-mcp-server-instructions", "--enable-memory",
    "--mode", "--autopilot", "--plan", "--max-autopilot-continues",
    "-r", "--resume", "--continue", "--session-id", "-n", "--name", "-C", "-w", "--worktree",
    "--output-format", "--stream", "-s", "--silent", "--share", "--share-gist", "--sync-session",
    "--usage-output-file", "--log-dir",
    # Extra directories are the worker's to give (add_dirs): copilot also loads skills and
    # agents from them as trusted configuration.
    "--add-dir",
    # Another config directory has other MCP servers, which `copilot mcp list` (run without
    # these args) wouldn't see: set COPILOT_HOME in the participant's env instead.
    "--config-dir",
    # Code of the user's own run in the session, other tools, or another output mode (1.0.127, #32).
    "--extension-preload", "--extension-sdk-path", "--experimental", "--dynamic-retrieval", "--decision",
    "--choice",
}
# Environment variables equivalent to permission flags (`copilot help environment`), and
# the opt-ins that load the checkout's own hooks, MCP servers and extensions (which run as
# processes of their own) in -p mode (off by default there).
# Where copilot finds its user configuration (COPILOT_HOME, else $HOME/.copilot, documented in
# GitHub's CLI config-dir reference) and the XDG base directories: anchored, never relative to a
# review's copy of the head (#225, #401 review t-1a996f).
# GH_CONFIG_DIR too: the GitHub CLI's logins, which Copilot can sign in with (copilot-neon-10 on PR #407).
_COPILOT_HOME_VARS = ("COPILOT_HOME", "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                      "GH_CONFIG_DIR")
_COPILOT_DROP_ENV = ("COPILOT_ALLOW_ALL", "COPILOT_ASSISTED_APPROVAL",
                     "GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS", "GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP",
                     "GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS",
                     # Lets web_fetch reach this machine's own services: only the live check's stub (#32).
                     "COPILOT_WEB_FETCH_ALLOW_LOCALHOST")
COPILOT_USAGE = {"input": "input", "output": "output", "cache_read": "cache_read", "cache_write": "cache_write"}
# Copilot's own usage-limit messages (`copilot help limits` and `help billing`, 1.0.108):
# "You've hit the rate limit for this model.", "You've hit your session rate limit.",
# "You've reached your weekly rate limit.", "You've hit your rate limit.", and the plan's
# "Plan: 100% used, resets <date>".  Not yet seen live.  Only the first is per model.
_COPILOT_MODEL_QUOTA = r"hit the rate limit for this model"
_COPILOT_QUOTA = (_COPILOT_MODEL_QUOTA, r"hit your (?:session )?rate limit", r"reached your (?:weekly|session) rate limit",
                  r"plan: 100% used", r"usage limit (?:reached|exceeded)")


def _copilot_strip(args: list[str], drop: set[str]) -> list[str]:
    """Remove ``drop`` options from a copilot argv slice, with their ``=value`` or the
    non-option tokens after them (copilot's variadic and optional values), up to a ``--``."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i:])
            break
        flag = a.split("=", 1)[0] if a.startswith("--") else a
        short = len(a) > 2 and a[0] == "-" and a[1] != "-" and a[:2] in drop  # -Cdir, -rID
        if flag in drop or short:
            i += 1
            if "=" not in a and not short:
                while i < len(args) and not args[i].startswith("-"):
                    i += 1
            continue
        out.append(a)
        i += 1
    return out


# Settings files whose ``hooks`` Copilot loads; the first two also hold ``disableAllHooks``.
_COPILOT_HOOK_SETTINGS = (".github/copilot/settings.json", ".github/copilot/settings.local.json",
                          ".claude/settings.json", ".claude/settings.local.json")


def _copilot_repo_hooks_check(cwd: str, repo_root: bool = True) -> None:
    """Refuse a checkout that defines repository hooks Copilot could run.

    Copilot loads a repository's hooks in -p mode when the folder is trusted, and nothing
    on its command line or in its environment switches them off (hooks reference, 1.0.108).
    A hook runs commands at session start, before and outside the turn's read-only tool
    set, and sees the review prompt.  agent-bus can't tell whether the user trusted the
    folder, so any repository hook fails the turn (#98).
    Copilot's own repo-wide off switch, ``disableAllHooks`` in .github/copilot/settings.json,
    is honoured as Copilot resolves it: settings.local.json, applied after it, wins.
    ``repo_root`` False: only ``cwd`` itself, for an added directory (a review's snapshot of
    its head, #111, which holds the head's own hook files)."""
    roots = [Path(cwd)]
    for d in (Path(cwd), *Path(cwd).parents) if repo_root else ():  # the repository root, where Copilot looks
        if (d / ".git").exists() or (d / ".jj").exists():
            if d != roots[0]:
                roots.append(d)
            break

    def load(f: Path):
        try:
            data = json.loads(f.read_text())
        except (OSError, UnicodeError, ValueError) as e:
            raise PeerSetupError(f"PEER_SETUP: can't read {f} to check it for Copilot hooks ({e}); "
                                 "refusing to run the turn") from e
        return data if isinstance(data, dict) else {}

    found = []
    plugins = []
    for root in roots:
        # Each file is read and parsed once, so a save between two reads can't slip past or
        # raise (#100).
        loaded = {rel: load(root / rel) for rel in _COPILOT_HOOK_SETTINGS if (root / rel).is_file()}
        settings = {rel: loaded[rel] for rel in _COPILOT_HOOK_SETTINGS[:2] if rel in loaded}
        # A trusted repository's settings can install and enable plugins, which bring hooks of
        # their own, whatever disableAllHooks says of the repository's own (#32, copilot-2 on PR #407).
        plugins += [root / rel for rel, data in loaded.items()
                    if data.get("enabledPlugins") or data.get("extraKnownMarketplaces")]
        off = None
        for rel in _COPILOT_HOOK_SETTINGS[:2]:  # the local file is applied last
            if "disableAllHooks" in settings.get(rel, {}):
                off = settings[rel]["disableAllHooks"]
        if off is True:
            continue
        settings.update({rel: loaded[rel] for rel in _COPILOT_HOOK_SETTINGS[2:] if rel in loaded})
        hooks_dir = root / ".github" / "hooks"
        try:
            hook_files = sorted(p for p in hooks_dir.iterdir() if p.suffix == ".json") if hooks_dir.is_dir() else []
        except OSError as e:
            raise PeerSetupError(f"PEER_SETUP: can't list {hooks_dir} to check it for Copilot hooks ({e}); "
                                 "refusing to run the turn") from e
        for f in hook_files:
            data = load(f)
            if data.get("hooks") and data.get("disableAllHooks") is not True:
                found.append(f)
        found += [root / rel for rel, data in settings.items() if data.get("hooks")]
    # Language servers: .github/lsp.json names commands a trusted folder starts in the
    # background, whatever the turn's tools are, and nothing switches them off for a run (Copilot
    # CLI's LSP docs; not probed live, #98).  disableAllHooks doesn't cover them.
    lsp = []
    for root in roots:
        f = root / ".github" / "lsp.json"
        if f.is_file() and load(f):
            lsp.append(f)
    if lsp:
        raise PeerSetupError(
            "PEER_SETUP: this checkout defines language servers Copilot can start outside a read-only turn ("
            + ", ".join(str(f) for f in lsp) + "); refusing to run the turn. Remove them to review it with Copilot.")
    if plugins:
        raise PeerSetupError(
            "PEER_SETUP: this checkout enables Copilot plugins, whose hooks can run outside a read-only turn ("
            + ", ".join(str(f) for f in plugins) + "); refusing to run the turn. Remove enabledPlugins and "
            "extraKnownMarketplaces from them to review it with Copilot.")
    if found:
        raise PeerSetupError(
            "PEER_SETUP: this checkout defines hooks Copilot can run outside a read-only turn ("
            + ", ".join(str(f) for f in found) + "); refusing to run the turn. Remove them, or set "
            "disableAllHooks to true in .github/copilot/settings.json or settings.local.json (the "
            "local file wins).")


# A workspace's own MCP server files (Copilot CLI's MCP docs): `.mcp.json` in each directory
# from the working directory up to the repository root, and `.github/mcp.json`.
_COPILOT_WORKSPACE_MCP = (".mcp.json", ".github/mcp.json")



def _copilot_workspace_mcp(d: str) -> list[str]:
    """The MCP servers an added directory's own files define (a review's snapshot of the head
    holds the head's).  `copilot mcp list` runs in the turn's directory and can't see them, so
    each is switched off by name too; one that can't be read or named fails the turn (#98)."""
    names: list[str] = []
    for rel in _COPILOT_WORKSPACE_MCP:
        f = Path(d) / rel
        if not f.is_file():
            continue
        try:
            data = json.loads(f.read_text())
        except (OSError, UnicodeError, ValueError) as e:
            raise PeerSetupError(f"PEER_SETUP: can't read {f} to switch off its MCP servers ({e}); "
                                 "refusing to run the turn") from e
        # The servers are under "mcpServers" or "servers", or are the top-level keys themselves
        # (a bare object): every object-valued key at either level is taken as a server name.
        if not isinstance(data, dict):
            raise PeerSetupError(f"PEER_SETUP: {f} isn't a JSON object, so agent-bus can't switch off its MCP "
                                 "servers; refusing to run the turn")
        # A bare server may itself be named "mcpServers" or "servers", and Copilot loads each
        # valid entry of a wrapper even when a sibling is invalid.  So both readings are switched
        # off: every object inside the key (a wrapped server, whatever it's named) and, when it
        # also holds a non-object (a server's command, url or args), the key itself.
        bad = PeerSetupError(f"PEER_SETUP: {f} has MCP servers agent-bus can't switch off; refusing to run "
                             "the turn")
        found = []
        for k, v in data.items():
            if k in ("mcpServers", "servers"):
                if not isinstance(v, dict):
                    raise bad
                found += [n for n, x in v.items() if isinstance(x, dict)]
                if any(not isinstance(x, dict) for x in v.values()):
                    found.append(k)
            elif isinstance(v, dict):
                found.append(k)
        if any(not (isinstance(n, str) and n and not n.startswith("-")) for n in found):
            raise bad
        names += [n for n in found if n not in names]
    return names


class CopilotAdapter(Adapter):
    """GitHub Copilot CLI (`copilot -p`, 1.0.108; issue #2)."""
    agent = "copilot"
    # 2: a review turn also gets its pinned head's read-only snapshot with --add-dir (#111).
    # 3: an added directory's own MCP servers are switched off too (#98).
    # 4: review turns run in the head's copy, every turn with -C <cwd> (#225).
    # 5: --disallow-temp-dir (a turn could read any file in the system temp dir, live 1.0.127), and
    # a gated turn in which a tool outside its tool list succeeds is stopped (#32).
    recipe = "5"
    headless = COPILOT_HEADLESS
    default_command = cfg.AGENT_INFO["copilot"]["cli"]
    # Every event type seen in live probes of 1.0.108 (2026-11-23), plus the error event its
    # code emits and prompt_cache_break (seen live in a resumed debrief turn, #100).
    known_events = frozenset({
        "session.start", "session.resume", "session.info", "session.mcp_servers_loaded", "session.tools_updated",
        "session.usage_checkpoint", "session.error", "session.warning", "session.indexed_search",
        "instruction.update", "user.message",
        "assistant.turn_start", "assistant.turn_end", "assistant.message_start", "assistant.message_delta",
        "assistant.message", "assistant.tool_call_delta", "assistant.reasoning", "assistant.reasoning_delta",
        "assistant.idle", "model.call_start", "model.call_finished", "model.call_final_result",
        "tool.execution_start", "tool.execution_complete", "prompt_cache_break", "result",
        # Seen live in 1.0.127 (2026-12-16, #32): managed_settings_resolved on resumed turns only.
        "session.model_change", "session.skills_loaded", "session.custom_agents_updated",
        "session.managed_settings_resolved"})
    web_tools = "fetch pages (no search tool)"
    web_note = " and fetch web pages"
    numbered_reads = False
    unlisted_add_dirs = True
    # Its review turns run in the copy of the head, as codex's and agy's do, so reads and
    # searches take short relative paths (#313).  A resumed session keeps the working directory
    # it started in, whatever directory the process runs in, unless -C names another: with -C it
    # moves there, keeps its history, and resumes even once its first directory is deleted
    # (live probes, 1.0.125, 2026-12-15, #225).  So every turn passes -C (``invocation``).
    snapshot_cwd = True
    resumes_elsewhere = True
    # Resumed there, it still read by absolute snapshot paths (#401's rerun of #225's scenario).
    cwd_move_note = True
    # session.usage_checkpoint counts the whole session: a resumed probe's turn reported
    # requests 4 / cost 2 after a first turn's 2 / 1.
    session_usage = True
    drop_env = _COPILOT_DROP_ENV
    # What else a turn may load, set only by `doctor --live`'s MCP control (#32): an MCP server
    # that may be live, and tools beyond ``tool_list`` it may run.
    live_servers_ok: frozenset = frozenset()
    extra_tools: frozenset = frozenset()
    quota_patterns = _COPILOT_QUOTA

    def classify(self, st, error):
        found = super().classify(st, error)
        # A harness for many vendors' models: one model's rate limit leaves the others usable.
        if found and re.search(_COPILOT_MODEL_QUOTA, error, re.IGNORECASE):
            found["scope"] = "model"
        return found

    def setting_args(self) -> list[str]:
        args = []
        if self.settings.get("model"):
            args += ["--model", self.settings["model"]]
        if self.settings.get("effort"):
            args += ["--reasoning-effort", self.settings["effort"]]
        return args

    def extra_args(self) -> list[str]:
        drop = set(_COPILOT_DROP)
        if self.settings.get("model"):
            drop.add("--model")
        if self.settings.get("effort"):
            drop |= {"--reasoning-effort", "--effort"}  # one option, two spellings
        return _copilot_strip(self.extra, drop)

    def anchored(self, env: dict[str, str]) -> dict[str, str]:
        """Also the directories copilot finds its user configuration from: COPILOT_HOME, else
        $HOME/.copilot (user-level settings, MCP servers and hooks), and the XDG base
        directories.  A relative one, from the worker's own environment or a configured env,
        resolves from the turn's working directory, which is now a review's copy of the head
        (#225), so it would name a directory in the reviewed tree.  Resolved from ``launch_dir``
        like PATH; with no ``launch_dir`` the turn runs where the worker would, as before.  An
        empty one is left to copilot."""
        env = super().anchored(env)
        if not self.launch_dir:
            return env
        fixed = {name: os.path.join(self.launch_dir, env[name]) for name in _COPILOT_HOME_VARS
                 if env.get(name) and not os.path.isabs(env[name])}
        return {**env, **fixed} if fixed else env

    def mcp_servers(self, cwd: str) -> list[str]:
        """Every MCP server copilot would load in ``cwd`` (user, workspace, plugin and
        built-in), so each can be switched off.  Raises if they can't be listed."""
        # The CLI as the turn launches it: from the checkout, also when the turn runs in a
        # review's copy of the head (#249).
        argv = [self.executable(), "mcp", "list", "--json"]
        # With the turn's own environment: a participant's configured env (#36) can point
        # copilot at another config directory, and so at other MCP servers.
        env = self.anchored({k: v for k, v in {**os.environ, **self.child_env()}.items() if k not in self.drop_env})
        env["AGENT_BUS_PEER"] = "mcp-list"
        try:
            out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=60,
                                 stdin=subprocess.DEVNULL, env=env)
            if out.returncode != 0:
                raise PeerSetupError(f"`copilot mcp list` failed: {out.stderr.strip()[:300]}")
            data = json.loads(out.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            raise PeerSetupError(f"could not list copilot MCP servers to disable them: {e}") from e
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            raise PeerSetupError("unexpected `copilot mcp list --json` output")
        bad = [n for n in servers if not (isinstance(n, str) and n and not n.startswith("-"))]
        if bad:
            raise PeerSetupError("`copilot mcp list --json` names a server that can't be switched off")
        return sorted(servers)

    def tool_list(self) -> list[str]:
        return list(COPILOT_TOOLS) + (list(COPILOT_WEB_TOOLS) if self.web_search else [])

    def gated(self) -> bool:
        """Whether the launch gate covers copilot (#32): then each turn checks the tools it runs."""
        from . import isolation
        return self.agent in isolation.GATED

    def end_check(self, st) -> None:
        """A gated turn that ends, however it ends (a result of any code, an error, an exit with no
        result), with a call of a tool outside its list that never came back as unavailable can't
        be shown to have run as its evidence says (copilot-neon-11 on PR #407)."""
        if self.gated() and st.unlisted and not st.abort:
            st.abort = ("ISOLATION_UNVERIFIED: copilot started a tool outside the turn's tool list that never came "
                        "back as unavailable; refusing to use the turn")

    def allowed_tools(self) -> set:
        return set(self.tool_list()) | set(self.extra_tools)

    @staticmethod
    def unlisted_ran(data: dict, st) -> bool:
        """Whether a tool.execution_complete shows a tool outside the turn's list ran: one whose
        start was outside it (``st.unlisted``), or that no start named, that didn't come back as
        "does not exist" (1.0.127's refusal of a tool the turn doesn't have).  Closes its call."""
        call = data.get("toolCallId")
        if not isinstance(call, str) or (call not in st.tool_names and data.get("success") is True):
            return True
        if call not in st.unlisted:
            return False
        st.unlisted.discard(call)
        # Only the CLI's own refusal of that very tool: its exact error, and its telemetry's
        # not_found where it reports one (1.0.127), never a substring of a tool's output (copilot-4).
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        tel = data.get("toolTelemetry") if isinstance(data.get("toolTelemetry"), dict) else {}
        props = tel.get("properties") if isinstance(tel.get("properties"), dict) else {}
        missing = (err.get("message") == f"Tool '{st.unlisted_names.get(call)}' does not exist."
                   and props.get("failure_reason", "not_found") == "not_found")
        return not (data.get("success") is False and missing)

    def isolation_request(self):
        return {"write": [f"--available-tools={','.join(self.tool_list())}",
                          *(f"--deny-tool={rule}" for rule in COPILOT_DENY), "--no-ask-user", "--disallow-temp-dir"],
                "mcp": ["--disable-builtin-mcps", "--disable-mcp-server <name>"]}

    def invocation(self, prompt, resume_id, cwd, add_dirs):
        _copilot_repo_hooks_check(cwd)
        tools = self.tool_list()
        # The prompt is read from stdin when -p is empty (live probe).  --no-auto-update runs
        # the binary agent-bus fingerprinted, not a newer copy it downloaded earlier.
        # -C: a resumed session would otherwise run in the directory it started in, not ``cwd``
        # (live probe, 1.0.125, #225): a review's earlier pass ran in another copy of the head,
        # deleted since.
        # --disallow-temp-dir: by default copilot lets a turn read the system temp dir and the user's
        # own files under /tmp (live, 1.0.127, #32); a turn's copy and added directories are given.
        argv = [self.command, "-p", "", "-C", cwd, "--output-format", "json", "--stream", "on", "--no-ask-user",
                "--no-auto-update", "--sync-session=off", "--disable-builtin-mcps", "--disallow-temp-dir",
                f"--available-tools={','.join(tools)}"]
        for rule in COPILOT_DENY:
            argv.append(f"--deny-tool={rule}")
        if self.web_search:
            argv.append("--allow-all-urls")
        off = self.mcp_servers(cwd)
        for d in add_dirs:
            _copilot_repo_hooks_check(d, repo_root=False)  # an added directory's files load too
        # A turn outside the checkout runs in a review's copy of the head (#249, #225), whose own
        # MCP files are read and switched off by name as an added copy's are: `copilot mcp list`
        # may leave out a folder's servers, and a file that can't be read fails the turn.
        outside = bool(self.launch_dir) and os.path.realpath(cwd) != os.path.realpath(self.launch_dir)
        for d in ([cwd] if outside else []) + list(add_dirs):
            off += [n for n in _copilot_workspace_mcp(d) if n not in off]
        for name in off:
            argv += ["--disable-mcp-server", name]
        for d in add_dirs:
            argv += ["--add-dir", d]
        argv += self.setting_args()
        sid = resume_id
        if resume_id:
            argv += ["--resume", resume_id]
        else:
            sid = new_uuid()
            argv += ["--session-id", sid]
        argv += self.extra_args()
        return Invocation(argv=argv, stdin=self.headless + prompt, external_id=sid)

    def parse_line(self, obj, st, emit):
        typ = obj.get("type")
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        gated = self.gated()
        if gated and not st.mcp_seen and (typ in ("assistant.message", "tool.execution_start")
                                          or (typ == "result" and not st.error and obj.get("exitCode") in (0, None))):
            # Copilot lists its MCP servers at startup, before the prompt is answered (1.0.127): a
            # reply, a tool or a clean end without that list can't be shown to have had them all
            # off (#32, t-2afcfb, copilot-neon-1).
            st.abort = ("ISOLATION_UNVERIFIED: copilot's turn went on without a session.mcp_servers_loaded event, "
                        "so agent-bus can't tell its MCP servers were off; refusing to use the turn")
            return
        if typ == "session.start" and isinstance(data.get("sessionId"), str):
            st.external_id = data["sessionId"]
        elif typ == "session.managed_settings_resolved" and gated:
            # An organization's or device's policy (1.0.127: reported on resumed turns): its hooks
            # run in every session, outside the turn's tools, and nothing switches them off (#32).
            # Managed plugins (enabledPlugins) can bring hooks of their own (copilot-1 on PR #407).
            keys = data.get("managedKeys")
            if not isinstance(keys, list) or any(w in str(k).lower() for k in keys for w in ("hook", "plugin")):
                st.abort = ("ISOLATION_UNVERIFIED: copilot's managed settings "
                            + ("weren't in the expected format" if not isinstance(keys, list) else "define hooks or plugins")
                            + ", which would run outside the turn's tools; refusing to use the turn")
        elif typ == "session.mcp_servers_loaded":
            # Fail closed: every server should come up disabled.  One that is live (or in a
            # state we don't know) wasn't switched off, so the turn stops before it runs.
            servers = data.get("servers")
            # Every record a dict with a string name, before anything is looked up (copilot-3 on PR #407).
            if not isinstance(servers, list) or not all(isinstance(s, dict) and isinstance(s.get("name"), str)
                                                        for s in servers):
                # A shape we can't check is format drift: fail closed rather than skip it (#100).
                st.abort = (f"{'ISOLATION_UNVERIFIED' if gated else 'PEER_SETUP'}: copilot's session.mcp_servers_loaded event isn't in the "
                            "expected format, so agent-bus can't check its MCP servers are off; "
                            "refusing to run the turn")
                return
            st.mcp_seen = True
            live = sorted({_safe_name(s.get("name")) for s in servers
                           if s.get("status") != "disabled" and s.get("name") not in self.live_servers_ok})
            if live:
                st.abort = (f"{'ISOLATION_UNVERIFIED' if gated else 'PEER_SETUP'}: copilot loaded MCP server(s) "
                            f"agent-bus didn't switch off ({', '.join(live)}); refusing to run the turn")
        elif typ == "assistant.message":
            content = data.get("content")
            if isinstance(content, str) and content.strip():
                st.final = content  # the last message with text is the reply
                emit_text(emit, content)
        elif typ == "tool.execution_start":
            args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            hint = next((args[k] for k in ("path", "pattern", "query", "url") if isinstance(args.get(k), str)), "")
            emit("tool", _short(f"{_safe_name(data.get('toolName'))} {hint}".strip()))
            call, name = data.get("toolCallId"), data.get("toolName")
            if gated and not (isinstance(call, str) and isinstance(name, str)):
                # A start that doesn't say which call of which tool (copilot-9 on PR #407).
                st.abort = ("ISOLATION_UNVERIFIED: copilot started a tool call agent-bus can't identify; refusing to "
                            "use the turn")
                return
            if isinstance(call, str):
                st.tool_names[call] = _safe_name(name)
            if gated and name not in self.allowed_tools():
                st.unlisted.add(call)
                st.unlisted_names[call] = name
        elif typ == "tool.execution_complete" and gated and self.unlisted_ran(data, st):
            # Only the tools the turn asked for can run (--available-tools).  A call to any other
            # starts and then fails as "does not exist" (1.0.127); one that succeeds or fails any
            # other way, or whose tool can't be told (no start event names it), means the turn
            # can't be shown to have run as its evidence says: stop it before its output is used
            # (#32, copilot-neon-3, copilot-4 on PR #407).
            call = data.get("toolCallId")
            st.abort = (f"ISOLATION_UNVERIFIED: copilot ran a tool outside the turn's tool list "
                        f"({st.tool_names.get(call, 'unknown') if isinstance(call, str) else 'unknown'}); "
                        "refusing to use the turn")
        elif typ == "tool.execution_complete" and data.get("success") is False:
            err = data.get("error")
            why = err.get("message") if isinstance(err, dict) else err
            call = data.get("toolCallId")
            name = st.tool_names.get(call, "tool") if isinstance(call, str) else "tool"
            emit("tool_failed", _short(name + (f": {why}" if isinstance(why, str) else ""), 200))
        elif typ == "session.usage_checkpoint":
            st.usage = _copilot_usage(data)
        elif typ == "session.error":
            st.error = _short(str(data.get("message") or data.get("errorType") or "error"), 800)
        elif typ == "result":
            if isinstance(obj.get("sessionId"), str):
                st.external_id = obj["sessionId"]
            code = obj.get("exitCode")
            if isinstance(code, int) and code != 0 and not st.error:
                st.error = f"copilot reported exit code {code}"
            self.end_check(st)


def _copilot_usage(data: dict) -> dict | None:
    """The session's token counts so far, summed over its models.  ``tokenDetails`` splits
    input from cache reads and writes (``usage.inputTokens`` is their sum); thinking is
    ``usage.reasoningTokens``."""
    snap = data.get("accountingSnapshot")
    models = snap.get("modelMetrics") if isinstance(snap, dict) else None
    if not isinstance(models, dict):
        return None
    total: dict = {}
    for m in models.values():
        if not isinstance(m, dict):
            continue
        details = m.get("tokenDetails") if isinstance(m.get("tokenDetails"), dict) else {}
        counts = usage_from({k: (v or {}).get("tokenCount") for k, v in details.items() if isinstance(v, dict)},
                            COPILOT_USAGE) or {}
        thinking = _num((m.get("usage") or {}).get("reasoningTokens")) if isinstance(m.get("usage"), dict) else None
        if thinking is not None:
            counts["thinking"] = thinking
        for k, v in counts.items():
            total[k] = total.get(k, 0) + v
    return total or None


_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,40}")
_PLUGIN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}@[A-Za-z0-9_.:-]{1,64}")


def _plugin_id(value: object) -> str:
    """A plugin's id ("<name>@<marketplace>") from a CLI event, fit for a thread notice, else "?"."""
    return value if isinstance(value, str) and _PLUGIN_ID.fullmatch(value) else "?"


def _safe_name(value: object) -> str:
    """A CLI-supplied identifier fit for a thread notice: a plain name as given, else "?".
    Never filtered down from free-form text, which could keep fragments of arguments."""
    return value if isinstance(value, str) and _NAME.fullmatch(value) else "?"


_AGY_HINT_KEYS = ("commandline", "command", "path", "absolutepath", "file", "directorypath", "searchdirectory",
                  "pattern", "query", "searchpath", "url")


def _agy_hint(params) -> str:
    """The most telling argument of an agy tool call.  Most parameter names are
    PascalCase, some lowercase (search_web's ``query``), so match case-insensitively."""
    if not isinstance(params, dict):
        return ""
    lowered = {str(k).lower(): v for k, v in params.items()}
    for key in _AGY_HINT_KEYS:
        val = lowered.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


ADAPTERS = {a.agent: a for a in (ClaudeAdapter, CodexAdapter, AntigravityAdapter, CopilotAdapter)}


def adapter(agent: str, config: Config, settings: dict | None = None, repo: str | None = None,
            read_repos: list[str] | tuple = ()) -> Adapter:
    """The adapter for a turn of participant ``agent``: its harness's, with its launch settings
    (and the web search switch of the allow-listed ``repo`` it runs in, if any, and of the
    thread's ``read_repos``, #118)."""
    harness = config.participant(agent).harness
    return ADAPTERS[harness](config, settings, participant=agent, repo=repo, read_repos=read_repos)


def web_search_report(agent: str, config: Config) -> dict:
    """What a headless turn of ``agent`` gets for web search, for `agent-bus agents` (#46):
    on or off for the participant, and the allow-listed repos that turn it off (#54)."""
    cls = ADAPTERS[config.harness_of(agent)]
    on = adapter(agent, config).web_search  # the same resolution the turn and preamble use
    off_in = config.web_search_off_repos() if on else []
    note = cls.web_tools if on else ("off" if cls.web_off_enforced
                                     else "off by instruction only: the CLI has no switch for it")
    if off_in:
        note += f"; off in {', '.join(off_in)}"
    return {"enabled": on, "off_enforced": cls.web_off_enforced, "tools": cls.web_tools, "note": note,
            "off_in_repos": off_in}


# The opening line of a reply's long-text block (#101): ```body or ~~~~body, CommonMark style.
_BODY_OPEN = re.compile(r"[ ]{0,3}(`{3,}|~{3,})[ \t]*body[ \t]*")
_FENCE_OPEN = re.compile(r"[ ]{0,3}(`{3,}|~{3,}).*")


def fenced_body(text: str) -> tuple[str | None, str]:
    """A reply's last block fenced as ``body`` (#101), and the reply without it.

    A peer can put a long proposal, vote reasons or review summary in such a block next to a
    small JSON object, so the long text needs no JSON escaping.  The block closes on a line of
    the same fence character, at least as long as the opening one (CommonMark), so a body
    fenced with four tildes can hold ``` code blocks.  Every body block is left out of the
    rest, which is where the reply's JSON is looked for: a block may quote JSON (an example
    verdict) that must never be taken for the reply's own.  An unclosed block (a reply cut
    short) and all that follows it are left out too, and then there is no body.  (None, text)
    when there is no body block at all."""
    lines = text.split("\n")
    found = None
    blocks: list[tuple[int, int]] = []
    cut = len(lines)
    i = 0
    while i < len(lines):
        m = _BODY_OPEN.fullmatch(lines[i]) or _FENCE_OPEN.fullmatch(lines[i])
        if not m:
            i += 1
            continue
        fence = m.group(1)
        close = re.compile(rf"[ ]{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*")
        end = next((j for j in range(i + 1, len(lines)) if close.fullmatch(lines[j])), None)
        if not _BODY_OPEN.fullmatch(lines[i]):
            # Any other code block (a ```json verdict, an example) is passed over whole, so a
            # body marker quoted inside one is not a block of its own.
            i = len(lines) if end is None else end + 1
            continue
        if end is None:
            cut = i
            break
        found = (i, end)
        blocks.append(found)
        i = end + 1
    kept = [line for n, line in enumerate(lines[:cut]) if not any(a <= n <= b for a, b in blocks)]
    if found is None or cut < len(lines):
        return None, "\n".join(kept)
    i, end = found
    return "\n".join(lines[i + 1:end]).strip("\n"), "\n".join(kept)


def extract_reply(text: str, field: str | Callable[[dict], str | None]) -> dict | None:
    """The reply's JSON object (extract_json), with its long-text ``field`` taken from a
    ```body block when the object leaves that field out or empty (#101).  ``field`` may
    depend on the object (a proposal's "proposal", a vote's "reasons").  With a body block,
    the object is looked for only outside it, so JSON quoted in the body is never taken for
    the reply's own."""
    body, rest = fenced_body(text)
    obj = extract_json(rest)
    if obj is None or body is None or not body.strip():
        return obj
    name = field(obj) if callable(field) else field
    if name and not (isinstance(obj.get(name), str) and obj[name].strip()):
        obj = {**obj, name: body}
    return obj


def extract_json(text: str) -> dict | None:
    """Find the last JSON object in a model's reply (bare, fenced, or inline)."""
    text = text.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    found = None
    i = text.find("{")
    while i != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except json.JSONDecodeError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            found = obj
        i = text.find("{", end)
    return found
