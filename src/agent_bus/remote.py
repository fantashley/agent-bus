"""Turns on another machine (#18; agreed on agent-bus threads t-2f0477 P5 and t-77e421 P2).

The machine where a discussion starts **owns** it: its bus holds the thread, and its worker
drives every turn.  A turn of ``agent@host`` goes down a one-shot pipe (``transport.py``) to
`agent-bus remote-turn` on that host, the **runner**, which runs it with its own adapter, its
own config and its own launch gate, and keeps no thread state: only its CLI's conversation (to
resume), a private scratch directory per ``scope``, a record of the sessions it started for that
scope (the only ones it will resume), and its version, quota and isolation caches.

Protocol 1, JSON lines.

Owner to runner (stdin): one request, then ``{"type": "heartbeat"}`` every ``heartbeat_s``
seconds, or ``{"type": "cancel"}``:

    {"protocol": 1, "op": "probe", "agents": [names]?, "settings": {name: {model, effort}}?}
    {"protocol": 1, "op": "run", "turn_id", "agent", "harness", "prompt", "scope",
     "timeout_s", "heartbeat_s", "resume_id"?, "settings"?}

Runner to owner (stdout): for a probe, one ``probe`` frame; for a run, ``start``, any number of
``event`` frames, and exactly one ``result`` with the request's ``turn_id``, then end of file and
exit status 0.  A request it can't serve gets one ``error`` frame.  Every frame is one line ending
in a newline.

A review pass (#18 stage 2, t-d9e1d6 P2; a runner that takes one says ``"capabilities":
["review-v1"]`` in its probe answer) is ``op: "review"``: the same fields as a run **without the
prompt**, so a runner that will refuse gets nothing of the thread.  The runner checks the agent,
the session and its launch gate, takes its scope's lock and answers ``ready`` with its caps
(or a ``result`` that refuses); only then the owner sends

    {"type": "prompt", "prompt", "tree": {"digest", "files", "bytes"}}

and the runner says whether it still holds exactly that tree (``{"type": "tree", "have"}``).  If
not, the owner streams it (``remotetree``: ``file`` and ``chunk`` frames, then ``tree_end``), the
runner verifies it and puts it at ``head/`` in the scope's scratch directory, the turn's working
directory.  From ``start`` on a review is a run.

A review whose thread names read repos or upstream files (#432, t-c454df P3; capability
``review-reads-v1``) has a second tree, at ``reads/`` beside ``head/``.  Its request says
``"reads": true``, so a runner from before it refuses the unknown field before ``ready`` and is
sent nothing.  Then the prompt frame carries ``"reads"``, that tree's manifest, and the runner's
answer ``"have_reads"``; the owner streams the head's tree and then this one, whichever are
missing.  Without it every frame is as it was, and the runner removes a ``reads/`` it still had.  The runner reads no repository of its own, and
no path of the owner's crosses the pipe.

The request has no command, path, environment, sender or trust: the runner decides what runs
(a read-only, gated, headless turn of one of its own agents) and where, and the owner decides
who said it (the address it scheduled) and that it is peer data.  No absolute time crosses the
pipe: the time limit, the heartbeat interval and a usage limit's reset are all relative, and
each side keeps them on its own monotonic clock.

Runner side: ``serve``.  Owner side: ``probe``, ``admit`` and ``run``.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import select
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from . import config as cfg
from . import remotetree as rt
from . import transport as tp
from .peers import TurnResult

PROTOCOL = 1
MAX_REQUEST = 4 * 1024 * 1024
MAX_TEXT = 2_000_000       # a reply; longer is cut (a local turn's is capped where it's posted)
MAX_EVENT = 4000
HEARTBEAT_S = 10.0
# After its time limit the owner waits this much longer for the result, for the runner's cleanup.
GRACE_S = 15.0
PROBE_TIMEOUT_S = 45.0
# How long the owner gives the request to be taken (a runner that never reads it), and the
# runner to end the stream cleanly once its result is in.
SEND_TIMEOUT_S = 30.0
CLOSE_S = 10.0
# How long a runner waits for its request.
REQUEST_TIMEOUT_S = 60.0
# What a runner of this build can do beyond protocol 1's probe and run (the probe says so).
REVIEW = "review-v1"
REVIEW_READS = "review-reads-v1"  # and its second tree: the read repos and upstream files (#432)
CAPABILITIES = (REVIEW, REVIEW_READS)
# A review's hand-off, each step on its own clock.  READY_S: the runner's checks and launch gate
# before it says ``ready``.  HAVE_S: hashing the tree it holds.  FRAME_S: the longest either side
# waits for the other's next frame of an upload.  UPLOAD_S: the whole upload.  VERIFY_S: the
# runner's last checks (the tree on disk, the gate again) before its turn's own time starts.
READY_S = 90.0
HAVE_S = 180.0
FRAME_S = 60.0
UPLOAD_S = 900.0
VERIFY_S = 180.0
# How long a review waits for another turn of its scope to finish before it is refused.
SCOPE_WAIT_S = 10.0
# The most scopes whose ``head/`` a runner keeps at once: a new one's upload removes the trees
# of the scopes used longest ago (never one with a turn running; its next turn is sent it
# again).  So the trees a runner holds are bounded: this many, each within its caps.
MAX_TREES = 32
SCOPE_MAX_AGE_S = 30 * 86400
SESSIONS_LOCK = ".lock"
TREES_LOCK = ".trees.lock"  # in remote/: held while room for a review's tree is counted and taken

# The progress events a runner may send (what the adapters emit): the owner's own lifecycle
# events (turn_start, turn_end, turn_limit) are never taken from the pipe.
EVENT_KINDS = frozenset({"api_retry", "checkin", "error", "format", "progress_note", "text", "thinking", "tool",
                         "tool_failed"})

_TURN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SCOPE = re.compile(r"[0-9a-f]{16,64}")
# A CLI's session id, which ends up on the peer CLI's command line: never anything that could
# be taken for an option.
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")

RUN_KEYS = frozenset({"protocol", "op", "turn_id", "agent", "harness", "prompt", "scope", "timeout_s",
                      "heartbeat_s", "resume_id", "settings"})
REVIEW_KEYS = (RUN_KEYS - {"prompt"}) | {"reads"}
PROMPT_KEYS = frozenset({"type", "prompt", "tree"})
PROBE_KEYS = frozenset({"protocol", "op", "agents", "settings"})
# Every key a result carries, and its type: a missing one, or anything else, makes it malformed.
RESULT_KEYS: dict[str, tuple] = {
    "type": (str,), "turn_id": (str,), "ok": (bool,), "text": (str,), "external_id": (str, type(None)),
    "error": (str, type(None)), "code": (str, type(None)), "timed_out": (bool,), "format_changed": (bool,),
    "incomplete": (bool,), "config_error": (bool,), "refused": (bool,), "launched": (bool,),
    "partial_usage": (bool,), "usage": (dict, type(None)), "session_usage": (dict, type(None)),
    "cost": (dict, type(None)), "quota": (dict, type(None)), "discard_session": (bool,),
}
# What a runner may refuse a turn with, besides its CLI's own failures.  SESSION_UNKNOWN: the
# session to resume isn't one it started for this scope and agent, or it no longer vouches for it.
# SCOPE_BUSY: another turn of the same scope (thread and agent) is still running there.
RUNNER_CODES = frozenset({"AGENT_UNAVAILABLE", "ISOLATION_UNVERIFIED", "BAD_REQUEST", "SESSION_UNKNOWN",
                          "SCOPE_BUSY"})
# The codes that come with ``discard_session``: the owner must drop the session it pinned.
DISCARD_CODES = frozenset({"ISOLATION_UNVERIFIED", "SESSION_UNKNOWN"})
USAGE_KEYS = frozenset({"input", "output", "cache_read", "cache_write", "thinking"})
COST_KEYS = frozenset({"usd", "basis", "provider", "key_source"})
QUOTA_KEYS = frozenset({"resets_in_s", "source", "scope"})
QUOTA_SOURCES = frozenset({"structured", "heuristic", "throttle", "auth"})
_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,40}")
# Set by the owner alone, on a turn it never sent (a result from the pipe can't carry it).
PROMPT_TOO_LARGE = "PROMPT_TOO_LARGE"
# The same, for a review whose tree the other machine's caps don't take, or that this machine
# couldn't read to send.
TREE_TOO_LARGE = "TREE_TOO_LARGE"
TREE_UNREADABLE = "TREE_UNREADABLE"
READS_TOO_LARGE = "READS_TOO_LARGE"  # TREE_TOO_LARGE, for the read repos and upstream files
# And for a review with that second tree, refused by a runner from before it (``REVIEW_READS``),
# as one downgraded since it was admitted is: it was sent the request alone.
READS_UNSUPPORTED = "READS_UNSUPPORTED"


class RemoteError(Exception):
    """A host that can't serve: HOST_UNREACHABLE or REMOTE_VERSION_MISMATCH."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def said(text: object, limit: int = 600) -> str:
    """Words from the other machine, made safe to quote in an error message or a notice here:
    one line, printable, capped.  They stay that machine's words (a gate's refusal, a reason),
    never instructions."""
    flat = " ".join(str(text or "").split())
    return "".join(c if c.isprintable() else "?" for c in flat)[:limit]


def _number(v: object, lo: float, hi: float) -> bool:
    """A real number in [lo, hi]: never a bool, a NaN or an infinity.  An int of any size is
    compared as it is (``math.isfinite`` raises for one past a float's range)."""
    if type(v) is int:
        return lo <= v <= hi
    return type(v) is float and math.isfinite(v) and lo <= v <= hi


def _encodable(obj: object) -> bool:
    """Whether every string in parsed JSON can be stored and sent: json.loads takes an escaped
    lone surrogate ("\\ud800"), which SQLite and a UTF-8 pipe then refuse."""
    try:
        json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, RecursionError, ValueError):
        return False
    return True


def _scrub(obj):
    """``obj`` with every string made valid Unicode (what can't be encoded becomes "?")."""
    if isinstance(obj, str):
        return obj.encode("utf-8", "replace").decode("utf-8")
    if isinstance(obj, dict):
        return {_scrub(k): _scrub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


class _Malformed(Exception):
    """A field of a frame isn't what the protocol allows."""


def _usage(d: object) -> dict | None:
    """A token report exactly as ``peers.format_usage`` and the usage table take it: some of
    USAGE_KEYS, each a non-negative integer.  _Malformed for anything else."""
    if d is None:
        return None
    if not isinstance(d, dict) or set(d) - USAGE_KEYS:
        raise _Malformed("usage")
    for v in d.values():
        if type(v) is not int or not 0 <= v <= 10**13:
            raise _Malformed("usage")
    return dict(d) or None


def _cost(d: object) -> dict | None:
    """A CLI's cost estimate as ``peers.format_cost`` takes it: ``usd`` (a finite, non-negative
    number) and short labels.  _Malformed for anything else."""
    if d is None:
        return None
    if not isinstance(d, dict) or set(d) - COST_KEYS or not _number(d.get("usd"), 0, 1e7):
        raise _Malformed("cost")
    for k in COST_KEYS - {"usd"}:
        if d.get(k) is not None and not (isinstance(d[k], str) and _LABEL.fullmatch(d[k])):
            raise _Malformed("cost")
    return {"usd": float(d["usd"]), **{k: d.get(k) for k in sorted(COST_KEYS - {"usd"})}}


def _quota(d: object) -> dict | None:
    """An out-of-usage report: how long until it resets (never a time of day), the kind, and
    whether it is for the turn's model alone.  _Malformed for anything else."""
    if d is None:
        return None
    if (not isinstance(d, dict) or set(d) - QUOTA_KEYS or not isinstance(d.get("source"), str)
            or d["source"] not in QUOTA_SOURCES):
        raise _Malformed("quota")
    left = d.get("resets_in_s")
    if left is not None and not _number(left, 0, 1e9):
        raise _Malformed("quota")
    if d.get("scope") is not None and d.get("scope") != "model":
        raise _Malformed("quota")
    return {"resets_in_s": left, "source": d["source"], "scope": d.get("scope")}


def _own(check: Callable[[object], dict | None], d: object) -> dict | None:
    """What this machine itself reports, cut to the protocol's shape (the runner's side)."""
    if isinstance(d, dict):
        keys = {_usage: USAGE_KEYS, _cost: COST_KEYS}[check]
        d = {k: v for k, v in d.items() if k in keys}
    try:
        return check(d)
    except _Malformed:
        return None


# --------------------------------------------------------------------------- runner


class _Input:
    """The runner's stdin, read from its descriptor with a time limit on every wait.  Never
    through Python's buffered reader: a thread blocked in one at interpreter shutdown aborts the
    process (and the request's ``readline`` could swallow the frames after it)."""

    def __init__(self, stream):
        self.fd = stream.fileno()
        self.buf = bytearray()
        self.eof = False

    def line(self, limit: int, timeout: float, stop: threading.Event | None = None) -> bytes | None:
        """The next line with its newline; b"" at end of file (a last line with no newline
        isn't one); None when ``timeout`` passed or ``stop`` was set.  ValueError for a line
        over ``limit`` bytes."""
        end = time.monotonic() + timeout
        while True:
            cut = self.buf.find(b"\n")
            if cut >= 0:
                if cut > limit:
                    raise ValueError("line over the size limit")
                line = bytes(self.buf[:cut + 1])
                del self.buf[:cut + 1]
                return line
            if len(self.buf) > limit:
                raise ValueError("line over the size limit")
            if self.eof:
                return b""
            left = end - time.monotonic()
            if left <= 0 or (stop is not None and stop.is_set()):
                return None
            ready, _, _ = select.select([self.fd], [], [], min(left, 0.25))
            if ready:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    self.eof = True
                self.buf += chunk


class _Runner:
    """One `agent-bus remote-turn`: a request on stdin, frames on stdout."""

    def __init__(self, stdin, stdout):
        self.input, self.stdout = _Input(stdin), stdout
        self._out_lock = threading.Lock()
        self.gone = threading.Event()       # the owner's side of the pipe closed, or went quiet
        self.cancel = threading.Event()     # the owner asked to stop
        self.done = threading.Event()       # the result is written: the stdin watcher may stop
        self.last_seen = time.monotonic()

    def out(self, obj: dict) -> None:
        if not _encodable(obj):  # a CLI's output that wasn't valid text: the owner takes none
            obj = _scrub(obj)
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        with self._out_lock:
            try:
                self.stdout.write(data)
                self.stdout.flush()
            except (OSError, ValueError):
                self.gone.set()

    def error(self, code: str, message: str) -> int:
        self.out({"type": "error", "code": code, "message": message, "protocol": PROTOCOL, "agent_bus": __version__})
        return 0

    def serve(self) -> int:
        try:
            return self._serve()
        except Exception as e:  # noqa: BLE001 - the owner gets an answer, never a bare exit
            return self.error("RUNNER_FAILED", f"remote-turn failed on that machine: {type(e).__name__}: {e}"[:500])

    def _serve(self) -> int:
        try:
            line = self.input.line(MAX_REQUEST, REQUEST_TIMEOUT_S)
        except ValueError:
            line = None
        if not line:
            return self.error("BAD_REQUEST", "no request, or one over the size limit")
        try:
            req = json.loads(line)
        except (ValueError, RecursionError):
            req = None
        if not isinstance(req, dict) or not _encodable(req):
            return self.error("BAD_REQUEST", "the request isn't a JSON object of valid text")
        if req.get("protocol") != PROTOCOL:
            return self.error("REMOTE_VERSION_MISMATCH",
                              f"this agent-bus ({__version__}) speaks remote-turn protocol {PROTOCOL}, "
                              f"not {str(req.get('protocol'))[:40]!r}")
        op = req.get("op")
        if op == "probe":
            if set(req) - PROBE_KEYS:
                return self.error("BAD_REQUEST", "unknown field(s) in the probe request")
            return self.probe(req)
        if op == "run":
            return self.run(req)
        if op == "review":
            return self.run(req, review=True)
        return self.error("BAD_REQUEST", f"unknown op {str(op)[:40]!r}")

    # ---- probe

    def probe(self, req: dict) -> int:
        from . import quota
        from .db import Bus
        from .peers import ADAPTERS, adapter, cli_version
        only, asked = req.get("agents"), req.get("settings")
        if only is not None and (not isinstance(only, list) or not all(isinstance(a, str) for a in only)):
            return self.error("BAD_REQUEST", "`agents` must be a list of names")
        if asked is not None and (not isinstance(asked, dict) or not all(
                isinstance(k, str) and isinstance(v, dict) for k, v in asked.items())):
            return self.error("BAD_REQUEST", "`settings` must be an object of name to settings")
        try:
            conf = cfg.Config.load()
            avail = conf.availability()
        except (ValueError, OSError) as e:
            return self.error("BAD_REQUEST", f"this machine's agent-bus config can't be loaded: {e}"[:500])
        bus = Bus()
        agents: dict[str, dict] = {}
        try:
            scratch = _scratch("probe")
            for name, info in avail.items():
                if only is not None and name not in only:
                    continue
                harness = conf.harness_of(name)
                entry: dict[str, Any] = {"harness": harness, "available": bool(info["available"]),
                                         "reason": str(info["reason"])[:300]}
                agents[name] = entry
                if not info["available"]:
                    continue
                try:
                    # The model and effort the turns would run with (the thread's, over this
                    # machine's own): a usage limit may be for one model alone.
                    settings = conf.peer_settings(name, (asked or {}).get(name))
                except ValueError as e:
                    entry["settings_error"] = str(e)[:300]
                    continue
                try:
                    ad = adapter(name, conf, settings)
                    entry["version"] = cli_version(bus, harness, ad.command, cwd=scratch)
                    entry["recipe"] = ADAPTERS[harness].recipe
                    ok, why = _gate(bus, conf, ad, scratch)[:2]
                    entry["gate"] = {"ok": ok, "error": why}
                    block = quota.block_for(bus, conf, name, settings)
                    if block:
                        entry["out_of_usage"] = _block_out(block)
                except Exception as e:  # noqa: BLE001 - one agent's trouble is that agent's answer
                    entry["gate"] = {"ok": False, "error": f"ISOLATION_UNVERIFIED: it could not be checked: {e}"[:500]}
        finally:
            bus.close()
        self.out({"type": "probe", "protocol": PROTOCOL, "agent_bus": __version__, "platform": sys.platform,
                  "capabilities": list(CAPABILITIES), "agents": agents})
        return 0

    # ---- run

    def result(self, turn_id: str, res: TurnResult, code: str | None = None, discard: bool = False,
               session_total: bool = False, quota_out: dict | None = None) -> int:
        # One consistent outcome (``_result`` on the owner refuses anything else): a success;
        # or a refusal; or out of usage; or a failure of the CLI's, with what it flagged.
        launched, refused = bool(res.launched), bool(res.refused)
        ext = res.external_id if isinstance(res.external_id, str) and _SESSION.fullmatch(res.external_id) else None
        ok = (bool(res.ok) and launched and not refused and not quota_out and code is None
              and bool((res.text or "").strip()) and ext is not None)
        # At most one kind of failure, the first that applies (the adapter gives one anyway).
        flags = dict.fromkeys(("timed_out", "config_error", "format_changed", "incomplete"), False)
        if not ok and not refused and not quota_out:
            first = next((k for k in flags if getattr(res, k)), None)
            if first:
                flags[first] = True
        usage = _own(_usage, res.usage) if launched else None
        self.out({"type": "result", "turn_id": turn_id, "ok": ok, "text": (res.text or "")[:MAX_TEXT] if ok else "",
                  "external_id": ext if launched else None,
                  "error": None if ok else str(res.error or "the turn failed")[:4000], "code": code,
                  **flags, "refused": refused, "launched": launched,
                  "partial_usage": bool(res.partial_usage),
                  # A CLI that reports its session's running total: never taken for the turn's own.
                  "usage": None if session_total else usage, "session_usage": usage if session_total else None,
                  "cost": _own(_cost, res.cost) if launched else None, "quota": quota_out,
                  "discard_session": bool(discard)})
        return 0

    def refuse(self, turn_id: str, code: str, message: str, discard: bool = False) -> int:
        return self.result(turn_id, TurnResult(ok=False, error=f"{code}: {message}", refused=True, launched=False),
                           code=code, discard=discard)

    def watch_stdin(self) -> None:
        """Heartbeats and a cancel from the owner; its EOF, or anything else, ends the turn.
        Stops once the result is written (``done``), so the process can exit cleanly."""
        try:
            while not self.done.is_set():
                line = self.input.line(4096, 3600.0, stop=self.done)
                if line is None:
                    continue
                if not line:
                    break
                try:
                    frame = json.loads(line)
                except (ValueError, RecursionError):
                    frame = None
                kind = frame.get("type") if isinstance(frame, dict) else None
                if kind == "heartbeat":
                    self.last_seen = time.monotonic()
                elif kind == "cancel":
                    self.cancel.set()
                    return
                else:
                    break  # not the protocol: stop rather than guess
        except (OSError, ValueError):
            pass
        if not self.done.is_set():
            self.gone.set()

    def run(self, req: dict, review: bool = False) -> int:
        """One turn.  ``review``: a review pass (``op: "review"``), whose prompt and copy of the
        head arrive only after this machine said it is ready to run it (``take_review``)."""
        from . import isolation, quota
        from .db import Bus
        from .peers import adapter, cli_version
        turn_id = req.get("turn_id")
        if not isinstance(turn_id, str) or not _TURN_ID.fullmatch(turn_id):
            return self.error("BAD_REQUEST", "the request has no usable turn_id")
        extra = set(req) - (REVIEW_KEYS if review else RUN_KEYS)
        if extra:
            # No command, path, environment, sender or trust is taken from the caller.
            return self.refuse(turn_id, "BAD_REQUEST", f"unknown field(s) in the request: {', '.join(sorted(extra))[:200]}")
        agent, harness, prompt, scope = req.get("agent"), req.get("harness"), req.get("prompt"), req.get("scope")
        resume_id, settings = req.get("resume_id"), req.get("settings")
        timeout_s, heartbeat_s = req.get("timeout_s"), req.get("heartbeat_s")
        if not isinstance(agent, str) or not cfg.PARTICIPANT_NAME.fullmatch(agent):
            return self.refuse(turn_id, "BAD_REQUEST", "`agent` must be one of this machine's participant names")
        if not review and (not isinstance(prompt, str) or not prompt.strip()):
            return self.refuse(turn_id, "BAD_REQUEST", "the prompt is empty")
        if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
            return self.refuse(turn_id, "BAD_REQUEST", "`scope` must be 16 to 64 lowercase hex digits")
        if resume_id is not None and (not isinstance(resume_id, str) or not _SESSION.fullmatch(resume_id)):
            return self.refuse(turn_id, "BAD_REQUEST", "`resume_id` isn't a session id")
        if settings is not None and not isinstance(settings, dict):
            return self.refuse(turn_id, "BAD_REQUEST", "`settings` must be an object")
        if not _number(timeout_s, 1, 86400) or not _number(heartbeat_s, 1, 300):
            return self.refuse(turn_id, "BAD_REQUEST", "`timeout_s` and `heartbeat_s` must be numbers of seconds")
        reads = req.get("reads", False)
        if type(reads) is not bool:
            return self.refuse(turn_id, "BAD_REQUEST", "`reads` must be true or false")
        try:
            conf = cfg.Config.load()
            avail = conf.availability()
        except (ValueError, OSError) as e:
            return self.refuse(turn_id, "AGENT_UNAVAILABLE", f"that machine's agent-bus config can't be loaded: {e}"[:500])
        info = avail.get(agent)
        if info is None or not info["available"]:
            return self.refuse(turn_id, "AGENT_UNAVAILABLE",
                               f"{agent} isn't available on that machine"
                               + (f" ({info['reason']})" if info else "; it has no participant of that name"))
        if conf.harness_of(agent) != harness:
            return self.refuse(turn_id, "AGENT_UNAVAILABLE",
                               f"{agent} runs on {conf.harness_of(agent)} on that machine, not {str(harness)[:40]!r}")
        try:
            settings = conf.peer_settings(agent, settings)
        except ValueError as e:
            return self.refuse(turn_id, "BAD_REQUEST", str(e)[:500])
        # Only a session this machine started for this scope and agent is resumed (and only
        # while it still vouches for it): the id alone, from the caller, proves nothing, and a
        # CLI would resume any conversation of this user's that it names.
        sessions = _Sessions(scope, agent, harness)
        if resume_id is not None and not sessions.knows(resume_id):
            return self.refuse(turn_id, "SESSION_UNKNOWN",
                               f"{agent} has no session {resume_id[:12]}… that this machine started for this "
                               "discussion and still vouches for; a new one can be started", discard=True)
        model = quota.effective_model(conf, agent, settings)
        bus = Bus()
        watcher = lock = None
        try:
            block = quota.block_for(bus, conf, agent, settings)
            if block:  # out of usage: don't spend a turn finding that out again
                return self.result(turn_id, TurnResult(ok=False, error=quota.describe(agent, block), launched=False),
                                   quota_out=_block_out(block))
            scratch = _scratch(scope)
            _sweep_scratch()
            if review:
                # Held until this process ends: no other turn of the scope replaces ``head/``
                # under this one's reviewer, or reads it half written.
                lock = _scope_lock(scratch)
                if lock is None:
                    return self.refuse(turn_id, "SCOPE_BUSY", f"another turn of {agent}'s for this thread is still "
                                                              "running on that machine")
            ad = adapter(agent, conf, settings)
            ok, why, g = _gate(bus, conf, ad, scratch)
            if not ok:
                return self.refuse(turn_id, "ISOLATION_UNVERIFIED", (why or "").removeprefix("ISOLATION_UNVERIFIED: "))
            if review:
                # Only now does the owner send anything of the thread: the prompt, then the tree.
                prompt = self.take_review(turn_id, scratch, min(conf.max_snapshot_bytes, rt.MAX_BYTES), reads)
                if prompt is None:
                    return 0  # said why, in an ``error`` frame
                # The upload took its time: the launch is gated as it is now.
                ad = adapter(agent, conf, settings)
                ok, why, g = _gate(bus, conf, ad, scratch)
                if not ok:
                    return self.refuse(turn_id, "ISOLATION_UNVERIFIED",
                                       (why or "").removeprefix("ISOLATION_UNVERIFIED: "))
            if ad.agent == "claude":  # the plugins its startup may list (#32), as Worker.isolation_gate
                ad.init_plugins = isolation.plugin_roots(g["descriptor"])
            self.out({"type": "start", "turn_id": turn_id, "agent_bus": __version__, "platform": sys.platform,
                      "harness": ad.agent, "version": cli_version(bus, ad.agent, ad.command, cwd=scratch),
                      "recipe": ad.recipe, "settings": settings})
            # The gate and the version probe took their time: the owner's heartbeats sent
            # meanwhile are read from here on.
            self.last_seen = started = time.monotonic()
            watcher = threading.Thread(target=self.watch_stdin, daemon=True)
            watcher.start()
            quiet = 3 * float(heartbeat_s)  # three missed heartbeats

            def stopped() -> bool:
                # On this machine's monotonic clock alone: the owner's clock, and this one's
                # wall clock, don't count.
                now = time.monotonic()
                if now - self.last_seen > quiet:
                    self.gone.set()  # a half-open connection: no EOF ever arrives
                return self.cancel.is_set() or self.gone.is_set() or now - started > float(timeout_s) + 5.0

            def emit(kind: str, text: str) -> None:
                if kind != "progress_note" or review:  # a discussion keeps none (#289)
                    self.out({"type": "event", "kind": str(kind)[:40], "text": str(text)[:MAX_EVENT]})

            # Until the rechecks below have passed, nothing of this scope is vouched for: a
            # runner that dies in between leaves its sessions unresumable.
            if not sessions.begin(resume_id):
                return self.refuse(turn_id, "SESSION_UNKNOWN",
                                   f"{agent}'s session was withdrawn on this machine just now; a new one can be "
                                   "started", discard=True)
            # Adapter.run ends the CLI's whole process group when ``stopped`` says so, or at
            # the time limit.  AGENT_BUS_PEER makes any agent-bus MCP server the CLI starts
            # refuse every call.
            res = ad.run(prompt, scratch, float(timeout_s), emit, resume_id=resume_id, add_dirs=[],
                         cancelled=stopped, peer_tag=turn_id)
            res, discard = _recheck(bus, ad, g, res, sessions)
            if not discard:
                sessions.settle(res.external_id if res.launched else None)
            if res.limits:  # first: a limit with no reset time takes it from these
                try:
                    bus.set_usage_limits(quota.subject(conf, agent), res.limits)
                except Exception:  # noqa: BLE001
                    pass
            quota_out = None
            if res.quota:
                quota_out = {"resets_in_s": None, "source": res.quota.get("source")
                             if res.quota.get("source") in QUOTA_SOURCES else "heuristic",
                             "scope": "model" if res.quota.get("scope") == "model" else None}
                reset = res.quota.get("resets_at")
                if _number(reset, 0, 1e12):
                    quota_out["resets_in_s"] = min(max(0.0, reset - time.time()), 1e9)
                try:
                    # This machine's own cache, and how far the limit reaches as it knows its
                    # account (one model on Bedrock, say); the owner is told either way.
                    quota_out = _block_out(quota.record(bus, conf, agent, model, res.quota))
                except Exception:  # noqa: BLE001
                    pass
            elif res.ok:
                try:
                    quota.clear_for(bus, conf, agent, model)
                except Exception:  # noqa: BLE001
                    pass
            return self.result(turn_id, res, code="ISOLATION_UNVERIFIED" if discard else None, discard=discard,
                               session_total=bool(ad.session_usage), quota_out=quota_out)
        finally:
            self.done.set()
            if watcher is not None:
                watcher.join(2.0)
            bus.close()
            if lock is not None:
                os.close(lock)

    def take_review(self, turn_id: str, scratch: str, max_bytes: int, reads: bool = False) -> str | None:
        """A review's second half of the hand-off, with the scope's lock held: say ``ready`` with
        this machine's caps, take the prompt and the tree's manifest, and make ``head/`` in
        ``scratch`` exactly that tree: the one already there, hashed again from disk, or the one
        the owner now sends, checked file by file (``remotetree.Receiver``).  ``reads``: the
        same for its second tree, ``reads/``; without it, one left there is removed, so what is
        on disk is what the prompt names.  Returns the prompt; None after an ``error`` frame,
        with nothing new left behind."""
        top = Path(scratch)
        for old in _trees_of(top):
            if old.name.startswith("."):  # an upload that never finished
                rt.remove(old)
        if not reads:
            rt.remove(top / rt.READS)
        self.out({"type": "ready", "turn_id": turn_id, "max_bytes": max_bytes, "max_files": rt.MAX_FILES})
        try:
            line = self.input.line(MAX_REQUEST, FRAME_S)
        except ValueError:
            line = None
        try:
            frame = json.loads(line) if line else None
        except (ValueError, RecursionError):
            frame = None
        keys = PROMPT_KEYS | ({"reads"} if reads else set())
        if (not isinstance(frame, dict) or set(frame) != keys or frame["type"] != "prompt" or not _encodable(frame)
                or not isinstance(frame["prompt"], str) or not frame["prompt"].strip()):
            self.error("BAD_REQUEST", "no prompt frame followed the review request")
            return None
        # Each tree's directory, manifest and extra check; both manifests before either is touched.
        want = {rt.NAME: (frame["tree"], None)}
        if reads:
            want[rt.READS] = (frame["reads"], rt.ReadsLayout())
        if not all(rt.manifest_ok(m, max_bytes) for m, _ in want.values()):
            self.error("BAD_REQUEST", "a tree's manifest is malformed, or over this machine's size caps")
            return None
        missing = [name for name, (m, _) in want.items()
                   if rt.digest(top / name, max_bytes) != (m["digest"], m["files"], m["bytes"])]
        stages: dict[str, Path] = {}
        if missing:
            # Room for them first (codex-5), and said before the owner sends a file: this scope's
            # own tree goes (it isn't the one wanted), and its place is taken by the new stage.
            for name in missing:
                rt.remove(top / name)
            made = _reserve_trees(top, missing)
            if made is None:
                self.error("BAD_REQUEST", f"this machine already holds {MAX_TREES} reviews' copies, all in use")
                return None
            stages = made
        answer = {"type": "tree", "turn_id": turn_id, "have": rt.NAME not in missing}
        if reads:
            answer["have_reads"] = rt.READS not in missing
        self.out(answer)
        end = time.monotonic() + UPLOAD_S  # for both
        receiver = None
        try:
            for name in missing:
                receiver = rt.Receiver(stages[name], *want[name])
                while not receiver.done:
                    left = end - time.monotonic()
                    try:
                        line = self.input.line(rt.MAX_FRAME, min(FRAME_S, left)) if left > 0 else None
                    except ValueError:
                        raise rt.Refused("a frame over the size limit") from None
                    if not line:
                        raise rt.Refused("the upload stopped" if line is None else "the connection closed")
                    try:
                        receiver.frame(json.loads(line))
                    except (ValueError, RecursionError):
                        raise rt.Refused("a frame that isn't JSON") from None
            for name in missing:
                os.rename(stages[name], top / name)
        except (rt.Refused, OSError) as e:
            if receiver is not None:
                receiver.close()
            for each in missing:
                rt.remove(stages[each])
                rt.remove(top / each)
            self.error("BAD_REQUEST", f"the copy of {'the head' if name == rt.NAME else 'the read repos and upstream files'} "
                                      f"wasn't taken: {e}"[:300])
            return None
        return frame["prompt"]


def _trees_of(scope: Path) -> list[Path]:
    """What ``scope`` (a scratch directory) holds of trees: its ``head/`` and ``reads/``, and any
    upload's stage (``.head-*``, ``.reads-*``)."""
    try:
        return [p for p in scope.iterdir() if p.name in (rt.NAME, rt.READS)
                or p.name.startswith((f".{rt.NAME}-", f".{rt.READS}-"))]
    except OSError:
        return []


def _reserve_trees(mine: Path, names: list[str]) -> dict[str, Path] | None:
    """A new, empty stage directory in ``mine`` (a scope's scratch directory, locked by the
    caller) for the upload of each tree in ``names``, or None when this machine already holds
    MAX_TREES scopes' trees and none can go (codex-5).  A scope counts once, whichever of
    ``head/`` and ``reads/`` it holds, and loses both together.

    Made under one lock for the whole machine (``remote/.trees.lock``, never removed), so two
    uploads never count the same room: every other scope that holds a tree or a stage
    counts, a stage whose upload is gone is removed (its scope's lock is free), and while there
    are MAX_TREES or more the one used longest ago whose lock is free loses its tree.  A scope
    whose lock is held has a turn running and keeps what it has.  The stage is made before the
    lock is released, so the next upload counts it."""
    import fcntl
    try:
        fd = os.open(mine.parent / TREES_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            others = [d for d in mine.parent.iterdir() if d != mine and d.is_dir() and not d.is_symlink()]
        except OSError:
            return None
        held: list[tuple[float, Path]] = []
        for d in others:
            if not _trees_of(d):
                continue
            lock = _scope_lock(str(d), wait=0.0)
            if lock is not None:
                try:  # no turn there: a stage is an upload that died
                    for p in _trees_of(d):
                        if p.name.startswith("."):
                            rt.remove(p)
                finally:
                    os.close(lock)
            if _trees_of(d):
                try:
                    held.append((d.stat().st_mtime, d))
                except OSError:
                    held.append((0.0, d))
        held.sort(key=lambda h: h[0])
        count = len(held)
        for _, d in held:
            if count < MAX_TREES:
                break
            lock = _scope_lock(str(d), wait=0.0)
            if lock is None:
                continue  # in use
            try:
                for p in _trees_of(d):
                    rt.remove(p)
                if not _trees_of(d):
                    count -= 1
            finally:
                os.close(lock)
        if count >= MAX_TREES:
            return None
        stages = {name: mine / f".{name}-{os.urandom(8).hex()}" for name in names}
        try:
            for stage in stages.values():
                stage.mkdir(mode=0o700)
        except OSError:
            for stage in stages.values():
                rt.remove(stage)
            return None
        return stages
    finally:
        os.close(fd)


def _scope_lock(scratch: str, wait: float | None = None) -> int | None:
    """An exclusive lock on a scope's scratch directory, waited for SCOPE_WAIT_S (or ``wait``
    seconds) at most; None when another runner still holds it, or the directory is gone.  It
    goes with the process, however that ends."""
    import fcntl
    try:
        fd = os.open(scratch, os.O_RDONLY)
    except OSError:
        return None
    end = time.monotonic() + (SCOPE_WAIT_S if wait is None else wait)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= end:
                os.close(fd)
                return None
            time.sleep(0.1)


def _block_out(block: dict) -> dict:
    """A usage block of this machine's as the protocol reports it: time left, never a time of
    day, and whether it is for one model alone."""
    return {"resets_in_s": min(max(0.0, block["until"] - time.time()), 1e9),
            "source": block["source"] if block["source"] in QUOTA_SOURCES else "heuristic",
            "scope": "model" if block.get("scope") else None}


@contextlib.contextmanager
def _sessions_lock():
    """The one lock every read-then-write of a session record, and the sweep of old records, is
    made under: an exclusive ``flock`` on ``remote-sessions/.lock``.  That file is never
    removed, so everyone locks the same inode (a lock file a sweep could unlink would let two
    holders in)."""
    import fcntl
    top = cfg.state_dir() / "remote-sessions"
    top.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(top, 0o700)
    fd = os.open(top / SESSIONS_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield top
    finally:
        os.close(fd)


def _sweep_sessions() -> None:
    """Remove the records of scopes no turn has touched for SCOPE_MAX_AGE_S, under the lock
    their writers hold and with each one's age read there, so a record being settled or revoked
    is never the one removed.  The lock file itself stays."""
    try:
        with _sessions_lock() as top:
            for f in top.iterdir():
                if f.name == SESSIONS_LOCK or f.is_symlink() or not f.is_file():
                    continue
                if f.stat().st_mtime < time.time() - SCOPE_MAX_AGE_S:
                    f.unlink(missing_ok=True)
    except OSError:
        pass


class _Sessions:
    """The sessions this machine started for one scope: the only ones a later request for that
    scope may resume.  One small file per scope, outside the scratch directory the CLI runs in.

    The record's ``state`` is "settled", or the nonce of the turn that is running, or
    "revoked".  ``begin`` puts this turn's nonce there before the CLI starts, and ``settle``
    makes the sessions resumable again only if that nonce is still there once the turn's
    rechecks have passed.  So a turn that failed them, a runner that died before finishing them,
    and a turn whose scope was revoked or begun again by another runner meanwhile all leave
    nothing to resume, whether or not the owner ever hears of it.  Every step re-reads the file
    under ``_sessions_lock``: what this object read earlier never overwrites a newer revocation."""

    KEEP = 32

    def __init__(self, scope: str, agent: str, harness: str):
        self.path = cfg.state_dir() / "remote-sessions" / f"{scope}.json"
        self.agent, self.harness = agent, harness
        self.nonce = os.urandom(12).hex()

    def _locked(self):
        return _sessions_lock()

    def _read(self) -> tuple[str, list[str]]:
        """(state, ids) as the file has them now; ("revoked", []) for no usable record of this
        agent's."""
        try:
            rec = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return "revoked", []
        if (not isinstance(rec, dict) or rec.get("agent") != self.agent or rec.get("harness") != self.harness
                or not isinstance(rec.get("state"), str) or not isinstance(rec.get("ids"), list)):
            return "revoked", []
        return rec["state"], [i for i in rec["ids"] if isinstance(i, str) and _SESSION.fullmatch(i)][-self.KEEP:]

    def _write(self, state: str, ids: list[str]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"agent": self.agent, "harness": self.harness, "state": state, "ids": ids}, f)
        os.replace(tmp, self.path)

    def knows(self, session: str) -> bool:
        """Whether ``session`` may be resumed now: started here for this scope and agent, with
        no turn of the scope unfinished and nothing revoked since."""
        with self._locked():
            state, ids = self._read()
        return state == "settled" and session in ids

    def begin(self, resume: str | None = None) -> bool:
        """A turn is about to start its CLI.  The sessions carry over only from a settled
        record: after a revocation, or a turn that never settled, none do.  False, and nothing
        written, when ``resume`` isn't resumable at this moment (``knows``, checked again under
        the lock: it may have been revoked since the request was checked)."""
        with self._locked():
            state, ids = self._read()
            if resume is not None and not (state == "settled" and resume in ids):
                return False
            self._write(self.nonce, ids if state == "settled" else [])
            return True

    def settle(self, new: str | None) -> bool:
        """The turn's rechecks passed: its sessions (the earlier ones, and the one it started
        or continued) may be resumed.  False, and nothing written, when the record is no longer
        this turn's (revoked, or begun again, since ``begin``)."""
        with self._locked():
            state, ids = self._read()
            if state != self.nonce:
                return False
            if isinstance(new, str) and _SESSION.fullmatch(new) and new not in ids:
                ids = [*ids, new][-self.KEEP:]
            self._write("settled", ids)
            return True

    def revoke(self) -> None:
        """Nothing of this scope may be resumed again, whatever any other runner settles."""
        with self._locked():
            self._write("revoked", [])


def _scratch(scope: str) -> str:
    """The private directory a scope's turns run in, the same one each time (a harness that
    keeps its sessions per directory resumes there)."""
    top = cfg.state_dir() / "remote"
    d = top / scope
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(top, 0o700)
    os.chmod(d, 0o700)
    os.utime(d)
    return str(d)


def _sweep_scratch() -> None:
    """Remove scratch directories no turn has used for SCOPE_MAX_AGE_S (best effort)."""
    top = cfg.state_dir() / "remote"
    try:
        old = [d for d in top.iterdir() if d.is_dir() and not d.is_symlink()
               and d.stat().st_mtime < time.time() - SCOPE_MAX_AGE_S]
    except OSError:
        return
    for d in old:
        rt.remove(d)  # a review's ``head/`` in it is read-only
    _sweep_sessions()  # and the records of the sessions started for them


def _gate(bus, conf: cfg.Config, ad, scratch: str) -> tuple[bool, str | None, dict]:
    """The launch gate for a remote turn (#32; t-77e421 P2): this machine's own live evidence for
    exactly this read-only launch, with **no waiver**, and only for a harness that has a gate."""
    from . import isolation
    g = isolation.gate(bus, conf, ad, "read-only", scratch, scratch)
    name = ad.participant
    if not g["gated"]:
        return False, (f"ISOLATION_UNVERIFIED: {name} runs on {ad.agent}, which has no live isolation check yet, so "
                       "it can't take turns for another machine"), g
    if not g["ok"]:
        return False, g["error"], g
    if g["waived"]:
        return False, (f"ISOLATION_UNVERIFIED: {name}'s {' and '.join(g['waived'])} isolation is waived on that "
                       f"machine (participants.{name}.isolation_waiver), not shown by a live check; a waiver "
                       f"doesn't count for another machine's turns. Run `{isolation.HINT.format(name=name)}` there"), g
    return True, None, g


def _recheck(bus, ad, g: dict, res: TurnResult, sessions: "_Sessions") -> tuple[TurnResult, bool]:
    """After the run, what ``Worker.recheck_sign_in`` and ``recheck_claude`` do for a local turn
    (#337, #32): a sign-in that changed while it ran, or a Claude startup that didn't match its
    evidence, fails the turn before its output is used and withdraws this machine's evidence for
    the launch, and every session this machine started for the scope (``sessions.revoke``): what
    such a session saw is never resumed, even if the owner never hears that the turn failed.
    Returns (the result, whether the owner must drop the session it pinned)."""
    import dataclasses

    from . import doctor, isolation
    desc = g.get("descriptor") or {}
    if not res.launched or not g.get("fingerprint"):
        return res, False
    name, why, caps, mark, exposure = ad.participant, None, ("write", "mcp"), isolation.TURN_RECHECK, ""
    if ad.agent == "claude":
        if res.refused and (res.error or "").startswith("ISOLATION_UNVERIFIED: "):
            why = "its startup didn't match its evidence: " + res.error.removeprefix("ISOLATION_UNVERIFIED: ")
        else:
            why = doctor.claude_sign_in_recheck(ad, desc.get("claude_auth"))
    else:
        basis = desc.get("cloud_config")
        if basis and basis.get("auth") == "chatgpt":
            why = doctor.codex_sign_in_recheck(desc.get("codex_home"), basis, desc.get("version"))
            caps, mark = ("mcp",), isolation.SIGN_IN_RECHECK
            exposure = "; a managed config's MCP servers may have started during the turn"
    if why is None:
        return res, False
    sessions.revoke()
    with bus.tx():
        bus.withdraw_isolation(g["fingerprint"], name, desc["mode"], desc,
                               ["INCONCLUSIVE", mark, f"after a turn, {why}{exposure}"], caps)
    hint = isolation.HINT.format(name=name)
    return dataclasses.replace(
        res, ok=False, text="", refused=True, timed_out=False, quota=None, format_changed=False, incomplete=False,
        config_error=False,
        error=f"ISOLATION_UNVERIFIED: {name}'s turn ran, but {why}{exposure}; its output wasn't used. Run "
              f"`{hint}` on that machine, then retry."), True


def serve(stdin=None, stdout=None) -> int:
    """`agent-bus remote-turn`: serve one request from stdin."""
    import signal
    runner = _Runner(stdin or sys.stdin.buffer, stdout or sys.stdout.buffer)
    # Told to stop (sshd ending the session, say): end the turn's process group first, as for a
    # closed pipe, instead of dying with the peer CLI still running.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, lambda *_: runner.gone.set())
        except (ValueError, OSError):
            pass  # not the main thread (a test)
    return runner.serve()


# --------------------------------------------------------------------------- owner


def scope_for(thread_id: str, address: str) -> str:
    """The opaque name of the runner's scratch directory for ``address``'s turns on a thread:
    stable, so its session resumes where it ran, and saying nothing about the thread."""
    seed = f"{os.uname().nodename}\0{cfg.db_path()}\0{thread_id}\0{address}"
    return hashlib.sha256(seed.encode()).hexdigest()[:32]


def _frame(line: bytes) -> dict | None:
    """One line from the pipe as a frame, or None: not JSON (or JSON nested past what Python
    parses), not an object, no ``type``, no newline at its end, or a string in it that isn't
    valid Unicode (a lone surrogate), which nothing here could store."""
    if not line.endswith(b"\n"):
        return None
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("type"), str) or not _encodable(obj):
        return None
    return obj


def _stderr(ch: tp.Channel) -> str:
    return said(" | ".join(ch.stderr_tail[-3:]))


def _open(conf: cfg.Config, alias: str) -> tp.Channel:
    host = conf.host(alias)
    try:
        return tp.for_host(host).open(host)
    except tp.TransportError as e:
        raise RemoteError("HOST_UNREACHABLE", f"{alias} can't be reached: {e}") from e


def _exit_error(alias: str, ch: tp.Channel, rc: int | None, what: str) -> RemoteError:
    """Why a pipe to ``alias`` gave no usable answer, from how its child ended."""
    detail = f" ({_stderr(ch)})" if ch.stderr_tail else ""
    if ch.transport == "ssh" and rc == tp.SSH_FAILED:
        return RemoteError("HOST_UNREACHABLE", f"{alias} can't be reached over ssh{detail}")
    if rc in (126, 127):
        return RemoteError("HOST_UNREACHABLE",
                           f"{alias} was reached, but its agent-bus wasn't found or couldn't run (exit {rc}): set "
                           f"hosts.{alias}.agent_bus to its absolute path{detail}")
    if rc not in (0, None):
        return RemoteError("REMOTE_VERSION_MISMATCH",
                           f"{alias}'s agent-bus didn't answer as remote-turn protocol {PROTOCOL} (exit {rc}): it "
                           f"may be older than this one{detail}")
    return RemoteError("HOST_UNREACHABLE", f"{alias} {what}{detail}")


def probe(conf: cfg.Config, alias: str, agents: list[str] | None = None,
          timeout: float = PROBE_TIMEOUT_S, settings: dict[str, dict] | None = None) -> dict:
    """Ask ``alias`` what it has: {"agent_bus", "platform", "agents": {name: {"harness",
    "available", "reason", "settings_error", "version", "recipe", "gate": {"ok", "error"} | None,
    "out_of_usage": {"resets_in_s", "source", "scope"} | None}}}.  ``settings`` ({name: model
    and effort}) are what the turns would run with, so a limit on one model is reported for
    that model.  RemoteError when it can't be reached or doesn't speak this protocol."""
    ch = _open(conf, alias)
    try:
        end = time.monotonic() + timeout
        req: dict[str, Any] = {"protocol": PROTOCOL, "op": "probe"}
        if agents is not None:
            req["agents"] = list(agents)
        if settings:
            req["settings"] = {k: v for k, v in settings.items() if v}
        sent = ch.send(req, timeout=min(SEND_TIMEOUT_S, timeout))
        line = ch.get(max(0.0, end - time.monotonic())) if sent else tp.EOF
        if line is None:
            ch.kill()
            raise RemoteError("HOST_UNREACHABLE", f"{alias} didn't answer within {round(timeout)} s")
        frame = _frame(line) if isinstance(line, bytes) else None
        extra = ch.get(max(0.0, min(CLOSE_S, end - time.monotonic()))) if frame is not None else tp.EOF
        rc = ch.close(grace=2.0)
        if frame is None or ch.broken:
            raise _exit_error(alias, ch, rc, "closed the connection without answering")
        if extra is not tp.EOF or rc != 0:
            # One answer, then the end: anything else isn't this protocol.
            raise _exit_error(alias, ch, rc, "didn't end its answer cleanly")
        if frame["type"] == "error":
            code = "REMOTE_VERSION_MISMATCH" if frame.get("code") == "REMOTE_VERSION_MISMATCH" else "HOST_UNREACHABLE"
            raise RemoteError(code, f"{alias} refused the probe: {said(frame.get('message'), 300)}")
        if frame["type"] != "probe" or frame.get("protocol") != PROTOCOL or not isinstance(frame.get("agents"), dict):
            raise RemoteError("REMOTE_VERSION_MISMATCH",
                              f"{alias}'s agent-bus didn't answer as remote-turn protocol {PROTOCOL}")
        caps = frame.get("capabilities")
        out: dict[str, Any] = {"agent_bus": said(frame.get("agent_bus"), 40), "platform": said(frame.get("platform"), 20),
                               # Only the ones this build knows: a stage-1 runner sends none.
                               "capabilities": sorted({c for c in caps if c in CAPABILITIES}
                                                      if isinstance(caps, list) and all(isinstance(c, str) for c in caps)
                                                      else ()),
                               "agents": {}}
        for name, a in list(frame["agents"].items())[:64]:
            if not isinstance(name, str) or not cfg.PARTICIPANT_NAME.fullmatch(name) or not isinstance(a, dict):
                continue
            gate = a.get("gate") if isinstance(a.get("gate"), dict) else None
            harness = a.get("harness")
            try:
                usage = _quota(a.get("out_of_usage"))
            except _Malformed:
                # Said to be out of usage, in no shape this machine reads: out, for an unknown time.
                usage = {"resets_in_s": None, "source": "heuristic", "scope": None}
            out["agents"][name] = {
                "harness": harness if isinstance(harness, str) and harness in cfg.HARNESS_INFO else None,
                "available": a.get("available") is True, "reason": said(a.get("reason"), 300),
                "settings_error": said(a["settings_error"], 300) if a.get("settings_error") else None,
                "version": said(a["version"], 80) if isinstance(a.get("version"), str) else None,
                "recipe": said(a["recipe"], 20) if isinstance(a.get("recipe"), str) else None,
                "gate": ({"ok": gate.get("ok") is True, "error": said(gate.get("error"), 1500) or None}
                         if gate else None),
                "out_of_usage": usage}
        return out
    finally:
        if ch.proc.poll() is None:
            ch.kill()


def admit(conf: cfg.Config, addresses: list[str], probe_fn: Callable[..., dict] | None = None,
          settings: dict[str, dict] | None = None, need: tuple[str, ...] = ()) -> dict[str, dict]:
    """The admission probe: before a job that would run ``addresses`` (``agent@host``) is
    queued, ask each host whether it can, with the model and effort each would run with
    (``settings``, by address).  ``need``: the capabilities each host must have (REVIEW for a
    review, REVIEW_READS for one with read repos or upstream files: a host from before one gets
    nothing of the change).  Raises BusError with HOST_UNREACHABLE,
    REMOTE_VERSION_MISMATCH, AGENT_UNAVAILABLE, ISOLATION_UNVERIFIED, USAGE_EXHAUSTED,
    AUTH_REQUIRED or BAD_REQUEST; returns {address: its probe entry}.  One pipe per host; never
    inside a database transaction."""
    from .db import BusError
    by_host: dict[str, list[str]] = {}
    for a in addresses:
        name, alias = cfg.split_address(a)
        by_host.setdefault(alias or "", []).append(name)
    found: dict[str, dict] = {}
    for alias, names in by_host.items():
        asked = {n: (settings or {}).get(f"{n}@{alias}") or {} for n in names}
        try:
            got = (probe_fn or probe)(conf, alias, names, settings=asked)
        except RemoteError as e:
            if e.code == "REMOTE_VERSION_MISMATCH":
                raise BusError("REMOTE_VERSION_MISMATCH", e.message) from e
            raise BusError("HOST_UNREACHABLE", e.message) from e
        lacks = next((c for c in need if c not in (got.get("capabilities") or ())), None)
        if lacks is not None:
            what = "reviews with read repos or upstream files" if lacks == REVIEW_READS else "reviews"
            raise BusError("REMOTE_VERSION_MISMATCH",
                           f"{alias}'s agent-bus ({got.get('agent_bus') or 'an older build'}) can't take {what} "
                           f"(it has no {lacks}): update agent-bus on {alias}"
                           + (", or start the review without them" if lacks == REVIEW_READS else "")
                           + ". Nothing of the change was sent.")
        for name in names:
            address = f"{name}@{alias}"
            entry = got["agents"].get(name)
            if entry is None or not entry["available"]:
                raise BusError("AGENT_UNAVAILABLE", f"{address} isn't available on {alias}"
                               + (f" ({entry['reason']})" if entry and entry["reason"] else
                                  "" if entry else ": it has no participant of that name"))
            expected = conf.harness_of(address)
            if entry["harness"] != expected:
                raise BusError("AGENT_UNAVAILABLE",
                               f"{address} runs on {entry['harness']} there, but this machine expects {expected}: "
                               f"fix hosts.{alias}.participants.{name}")
            if entry.get("settings_error"):
                raise BusError("BAD_REQUEST", f"{alias} doesn't take {address}'s settings: {entry['settings_error']}")
            gate = entry["gate"]
            if gate is None or not gate["ok"]:
                why = (gate or {}).get("error") or "ISOLATION_UNVERIFIED: its launch gate gave no answer"
                raise BusError("ISOLATION_UNVERIFIED", f"on {alias}: " + why.removeprefix("ISOLATION_UNVERIFIED: ")
                               + f" (run that command on {alias}, not here)")
            if entry["out_of_usage"]:
                left = entry["out_of_usage"]["resets_in_s"]
                when = (f" until about {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(time.time() + left))}"
                        if left is not None else "")
                # That machine keeps the block itself, so it is lifted there.
                clear = f"`agent-bus agents --clear-quota {name}` on {alias}"
                if entry["out_of_usage"]["source"] == "auth":
                    raise BusError("AUTH_REQUIRED", f"{address} can't authenticate on {alias}: sign its CLI in again "
                                                    f"there, then run {clear}")
                raise BusError("USAGE_EXHAUSTED", f"{address} is out of usage on {alias}{when}, as {alias} remembers "
                                                  f"it; if that is no longer so, run {clear}")
            found[address] = entry
    return found


def unreachable(address: str, why: str) -> TurnResult:
    """A turn the owner got no acceptable result for: nothing of it is used."""
    return TurnResult(ok=False, error=f"REMOTE_UNREACHABLE: {why}", unreachable=True, launched=False)


def _result(address: str, turn_id: str, frame: dict) -> TurnResult | None:
    """A ``result`` frame as a TurnResult, or None for one that isn't exactly what the protocol
    allows: a missing or unknown key (a ``sender`` or ``trust``, say), a wrong type, another
    turn's id, a usage, cost or quota report in another shape, or fields that contradict each
    other (a success that also failed, a discard that isn't a refusal)."""
    if set(frame) != set(RESULT_KEYS):
        return None
    if any(type(frame[k]) not in RESULT_KEYS[k] for k in frame):
        return None
    if frame["turn_id"] != turn_id:
        return None
    code, ext = frame["code"], frame["external_id"]
    if code is not None and code not in RUNNER_CODES:
        return None
    if ext is not None and not _SESSION.fullmatch(ext):
        return None
    try:
        usage, session_usage, cost, q = (_usage(frame["usage"]), _usage(frame["session_usage"]),
                                         _cost(frame["cost"]), _quota(frame["quota"]))
    except _Malformed:
        return None
    ok, refused, launched, discard = frame["ok"], frame["refused"], frame["launched"], frame["discard_session"]
    failed = [k for k in ("timed_out", "format_changed", "incomplete", "config_error") if frame[k]]
    if usage and session_usage:
        return None  # the turn's own count, or its session's running total: one CLI reports one
    if ok:
        # A success is only that, as the adapter defines one (``Adapter.run``): it ran, it left
        # a reply and a session to resume, nothing went wrong, and nothing says why not.
        if (not launched or refused or discard or failed or q or code is not None or frame["error"] is not None
                or not frame["text"].strip() or ext is None):
            return None
    else:
        # And a failure is one kind of failure: refused, out of usage, or one thing the CLI did.
        if len(failed) + bool(refused) + bool(q) > 1:
            return None
        if code is not None and not refused:
            return None  # a runner's own code is a refusal
        if discard and not (refused and code in DISCARD_CODES):
            return None  # only a refusal for a withdrawn or unknown session discards one
        if code == "SESSION_UNKNOWN" and not discard:
            return None
        if code == "ISOLATION_UNVERIFIED" and discard != launched:
            return None  # the gate refuses before a launch; evidence is withdrawn after one
        if code in ("AGENT_UNAVAILABLE", "BAD_REQUEST", "SESSION_UNKNOWN", "SCOPE_BUSY") and launched:
            return None  # those are said before anything runs
        if frame["text"]:
            return None  # a failed turn has no reply
        if not launched and (ext is not None or usage or session_usage or cost):
            return None  # nothing ran, so nothing came of it
    quota = None
    if q is not None:
        quota = {"resets_at": time.time() + q["resets_in_s"] if q["resets_in_s"] is not None else None,
                 "source": q["source"]}
        if q["scope"] == "model":
            quota["scope"] = "model"
    res = TurnResult(
        ok=ok, text=frame["text"][:MAX_TEXT] if ok else "", external_id=ext,
        error=None if ok else (frame["error"] or "the turn failed on its machine"),
        timed_out=frame["timed_out"], format_changed=frame["format_changed"], incomplete=frame["incomplete"],
        config_error=frame["config_error"], refused=refused, launched=launched,
        partial_usage=frame["partial_usage"], usage=usage, session_usage=session_usage, cost=cost, quota=quota)
    res.discard_session = discard
    res.remote_code = code
    return res


def _hand_off(ch: tp.Channel, alias: str, turn_id: str, prompt: str, tree: rt.Tree,
              cancelled: Callable[[], bool], pending: list, reads: rt.Tree | None = None) -> tuple[str, Any]:
    """A review's hand-off after its request went out (see the module's note): wait for the
    runner's ``ready``, send the prompt and the tree's manifest, and the tree itself unless the
    runner holds it (and the same for ``reads``, the second tree, when there is one).  Returns ("ok", None) once the runner has everything, for ``run`` to go on
    reading; ("why", text) when nothing of the turn can be used; ("cancelled", None); or
    ("refused", TurnResult) for this machine's own refusal, with the pipe closed.  A line that
    isn't the next step of the hand-off (a ``result`` that refuses, an ``error``, the end of
    the stream) is left in ``pending`` and the outcome is ("early", None): ``run`` judges that
    line by its rules for exactly one result, and takes nothing from it but a refusal made
    before any launch, since the runner was never given the whole turn (codex-4)."""

    def await_frame(kind: str, limit: float):
        end = time.monotonic() + limit
        while True:
            if cancelled():
                return "cancelled"
            left = end - time.monotonic()
            if left <= 0:
                return None
            line = ch.get(min(0.25, left))
            if line is None:
                continue
            frame = _frame(line) if isinstance(line, bytes) else None
            if frame is not None and frame["type"] == kind and frame.get("turn_id") == turn_id:
                return frame
            pending.append(line)
            return "other"

    def stop(outcome: str, value=None) -> tuple[str, Any]:
        ch.close(grace=2.0)
        return outcome, value

    ready = await_frame("ready", READY_S)
    if ready == "cancelled":
        return stop("cancelled")
    if ready is None:
        return "why", f"{alias} didn't say it was ready for the review within {round(READY_S)} s"
    if ready == "other":
        return "early", None
    cap, most = ready.get("max_bytes"), ready.get("max_files")
    if type(cap) is not int or type(most) is not int or set(ready) != {"type", "turn_id", "max_bytes", "max_files"}:
        return "why", f"{alias} sent a malformed ready frame"
    for each, what, code in ((tree, "the head's tree", TREE_TOO_LARGE),
                             (reads, "the tree of read repos and upstream files", READS_TOO_LARGE)):
        if each is not None and (each.bytes > cap or len(each.files) > most):
            return stop("refused", TurnResult(
                ok=False, refused=True, launched=False, remote_code=code,
                error=f"{what} ({len(each.files)} files, {each.bytes} bytes) is over what {alias} takes"))
    frame = {"type": "prompt", "prompt": prompt, "tree": tree.manifest()}
    if reads is not None:
        frame["reads"] = reads.manifest()
    if not ch.send(frame, timeout=SEND_TIMEOUT_S, cancelled=cancelled):
        return stop("cancelled") if cancelled() else ("why", f"{alias} didn't take the review's prompt")
    have = await_frame("tree", HAVE_S)
    if have == "cancelled":
        return stop("cancelled")
    if have is None:
        return "why", f"{alias} didn't say whether it holds the review's files within {round(HAVE_S)} s"
    if have == "other":
        return "early", None
    answers = {"have": tree, **({"have_reads": reads} if reads is not None else {})}
    if any(type(have.get(k)) is not bool for k in answers) or set(have) != {"type", "turn_id", *answers}:
        return "why", f"{alias} sent a malformed tree frame"
    end = time.monotonic() + UPLOAD_S  # for both
    try:
        for frame in itertools.chain.from_iterable(rt.frames(each) for k, each in answers.items() if not have[k]):
            left = end - time.monotonic()
            if left <= 0 or not ch.send(frame, timeout=min(FRAME_S, max(0.0, left)), cancelled=cancelled):
                if cancelled():
                    return stop("cancelled")
                # It may have said why (an ``error`` frame) before it stopped reading.
                line = ch.get(5.0)
                if line is None:
                    return "why", f"{alias} stopped taking the review's files"
                pending.append(line)
                return "early", None
    except OSError as e:
        return stop("refused", TurnResult(
            ok=False, refused=True, launched=False, remote_code=TREE_UNREADABLE,
            error=f"this machine's copy of the review's files couldn't be read to send ({type(e).__name__})"))
    return "ok", None


def run(conf: cfg.Config, address: str, *, turn_id: str, prompt: str, scope: str, timeout_s: float,
        resume_id: str | None = None, settings: dict | None = None, emit: Callable[[str, str], None],
        cancelled: Callable[[], bool] = lambda: False, heartbeat_s: float = HEARTBEAT_S,
        on_start: Callable[[dict], None] | None = None, tree: rt.Tree | None = None,
        reads: rt.Tree | None = None) -> TurnResult:
    """One turn of ``address`` on its machine.  Exactly one result is accepted: a complete,
    newline-terminated ``result`` frame with this ``turn_id``, arriving before the time limit
    plus GRACE_S, followed by nothing but the end of the stream and exit status 0 within
    CLOSE_S.  A pipe that can't be opened or drops, a runner that doesn't take the request,
    crashes, stalls or doesn't end cleanly, a malformed, partial, duplicate, mismatched or late
    result: all are ``unreachable`` and nothing of the turn is used.  ``cancelled`` (the
    worker's: a cancel, or its lease lost) sends a cancel and closes the pipe, which ends the
    turn's process group on the runner.  Nothing here waits on the other machine without a time
    limit.

    ``tree``: a review pass (``op: "review"``), whose prompt and copy of the head (``tree``) go
    out only once the runner said it is ready (``_hand_off``); the turn's time limit starts
    after that.  ``reads``: with ``tree``, the review's second tree (read repos and upstream
    files, #432), an empty one included."""
    name, alias = cfg.split_address(address)
    req = {"protocol": PROTOCOL, "op": "run" if tree is None else "review", "turn_id": turn_id, "agent": name,
           "harness": conf.harness_of(address), "scope": scope,
           "timeout_s": float(timeout_s), "heartbeat_s": float(heartbeat_s)}
    if tree is None:
        req["prompt"] = prompt
    elif reads is not None:
        req["reads"] = True
    if resume_id is not None:
        req["resume_id"] = resume_id
    if settings:
        req["settings"] = settings
    if len(json.dumps({**req, "prompt": prompt})) > MAX_REQUEST - 1024:
        return TurnResult(ok=False, refused=True, launched=False, remote_code=PROMPT_TOO_LARGE,
                          error=f"the turn's prompt is over the {MAX_REQUEST // (1024 * 1024)} MiB a remote "
                                "request may hold")
    try:
        ch = _open(conf, alias or "")
    except RemoteError as e:
        return unreachable(address, e.message)
    found: TurnResult | None = None
    why = None  # why nothing of the turn is used: a full sentence naming the host
    sent = f"{alias} sent"
    pending: list = []  # lines a review's hand-off read that weren't its own
    handed = True       # a review: whether the runner was given the whole turn (prompt and tree)
    try:
        # The clock starts before the request goes out: a runner that never reads it is
        # given SEND_TIMEOUT_S, not forever.
        now = time.monotonic()
        deadline = now + float(timeout_s) + GRACE_S
        next_beat = now + heartbeat_s
        closing_by = None  # once a result is in: by when the runner must have ended the stream
        beating = True     # heartbeats go out until the result is in, or the pipe stops taking them
        if not ch.send(req, timeout=min(SEND_TIMEOUT_S, float(timeout_s)), cancelled=cancelled):
            if cancelled():
                ch.close(grace=2.0)
                return TurnResult(ok=False, error="cancelled", launched=False)
            why = f"{alias} didn't take the request (the connection closed, or nothing there is reading it)"
        if why is None and tree is not None:
            outcome, value = _hand_off(ch, alias or "", turn_id, prompt, tree, cancelled, pending, reads)
            if outcome == "cancelled":
                return TurnResult(ok=False, error="cancelled", launched=False)
            if outcome == "refused":
                return value
            why = value if outcome == "why" else None
            handed = outcome == "ok"
            # The turn's own time starts now, after the runner's last checks of the tree.
            now = time.monotonic()
            deadline = now + VERIFY_S + float(timeout_s) + GRACE_S
            next_beat = now + heartbeat_s
        while why is None:
            now = time.monotonic()
            if cancelled():
                ch.send({"type": "cancel"}, timeout=2.0)
                ch.close(grace=10.0)
                return TurnResult(ok=False, error="cancelled", launched=found is not None)
            if closing_by is not None and now >= closing_by:
                why = f"{alias} didn't end the connection after its result"
                break
            if now >= deadline:
                why = f"{alias} sent no result within the turn's time limit"
                break
            if beating and now >= next_beat:
                next_beat = now + heartbeat_s
                # A heartbeat that can't be written doesn't fail the turn by itself (the runner
                # may just have finished): the stream's end, or the deadline, says what happened.
                beating = ch.send({"type": "heartbeat"}, timeout=1.0)
            line = pending.pop(0) if pending else ch.get(0.25)
            if line is None:
                continue
            if line is tp.EOF:
                # The runner has until the same moment to exit: one that is still there then is
                # ended, and its status isn't 0.
                until = deadline if closing_by is None else closing_by
                rc = ch.close(grace=max(0.0, min(5.0, until - time.monotonic())))
                if ch.broken:
                    why = f"{alias} {ch.broken}"
                elif found is None:
                    why = _exit_error(alias or "", ch, rc, "closed the connection before the result").message
                elif rc != 0:
                    why = f"{alias}'s runner ended with status {rc} after its result"
                elif time.monotonic() > until:
                    why = f"{alias}'s runner ended too late after its result"
                break
            frame = _frame(line)
            if frame is None:
                why = f"{sent} a line that isn't a protocol frame"
            elif found is not None:
                why = f"{sent} more output after the result"  # a duplicate, or anything else: none of it counts
            elif frame["type"] == "event":
                kind, text = frame.get("kind"), frame.get("text")
                if not isinstance(kind, str) or not isinstance(text, str):
                    why = f"{sent} a malformed event"
                else:
                    emit(kind if kind in EVENT_KINDS else "remote", text[:MAX_EVENT])
            elif frame["type"] == "start" and not handed:
                why = f"{sent} a start for a review it was never given"
            elif frame["type"] == "start":
                if frame.get("turn_id") != turn_id:
                    why = f"{sent} a start for another turn"
                elif on_start is not None:
                    on_start({k: said(frame.get(k), 80) for k in ("agent_bus", "platform", "harness", "version",
                                                                   "recipe")})
            elif frame["type"] == "error":
                why = f"{alias} refused the request: {said(frame.get('message'), 300)}"
            elif frame["type"] == "result":
                found = _result(address, turn_id, frame)
                if found is None:
                    why = f"{sent} a malformed result"
                elif not handed and (found.ok or found.launched or not found.refused):
                    # Only a refusal before any launch can come from a runner that never got
                    # the prompt and the tree: a verdict from one is no verdict on this change.
                    why = f"{sent} a result for a review it was never given"
                else:
                    if (reads is not None and not handed and found.remote_code == "BAD_REQUEST"
                            and "unknown field" in (found.error or "")):
                        found.remote_code = READS_UNSUPPORTED
                    # Nothing more goes to the runner: it sees the end of its input, and must
                    # end its own side cleanly for the result to count.
                    beating = False
                    ch.end_input()
                    closing_by = min(deadline, time.monotonic() + CLOSE_S)
            else:
                why = f"{sent} an unknown frame type {said(frame['type'], 40)!r}"
        if why is not None:
            # Raw remote stderr goes to events only; the thread's notice has fixed wording.
            if ch.stderr_tail:
                emit("remote_stderr", _stderr(ch))
            return unreachable(address, why)
        assert found is not None
        return found
    finally:
        if ch.proc.poll() is None:
            ch.kill()
        ch.close(grace=0.5)
