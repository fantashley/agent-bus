"""Codex writable turns (#17 stage 2, PR 2 of 3; docs/design/writable-participants.md).

A change thread's job runs one Codex turn in the thread's workspace (``writable``'s substrate,
PR 1), contained in a systemd scope and a cgroup namespace of its own; once the turn ends, the
scope is emptied (``writable.quiesce``) and only then is the workspace committed and published as
``refs/agent-bus/<thread>/<n>`` (``writable.publish``).  A revision resumes the same session in
the same workspace and publishes n + 1, again on the base.

- ``start`` and ``revise`` are internal entry points: no CLI command or MCP tool calls them in
  this PR.  PR 3's `agent-bus change start` / `revise` (human-only, with provenance) will; until
  then they serve the tests and the owner's live check.
- ``run`` is the change job (``Worker._run`` dispatches a "change" job here).

The thread's workspace lock (``writable.ws_lock``) is held from the checks before the turn through
its publication: sweep and prune skip the thread meanwhile.  A cancel publishes nothing unless it
lands after the publication's intent is recorded (``Bus.begin_publication``); a turn that timed out
is published as partial, after quiescence like any other.
"""
from __future__ import annotations

import os

from . import config as cfg
from . import prompts, snapshot, writable
from .db import HUMAN, SYSTEM, Bus, BusError

# Limits of the first slice (docs/design/writable-participants.md "Limits").
TURN_DEFAULT_S = 20 * 60
TURN_MAX_S = 60 * 60
MAX_REVISIONS = 5
MAX_OPEN_PER_REPO = 2
# How long a turn's scope gets to empty after cgroup.kill.
QUIESCE_S = 30.0
# The harnesses a change can run on (Claude, Antigravity and Copilot: PEER_WRITE_UNSUPPORTED).
WRITERS = frozenset({"codex"})


def check_opt_in(conf: cfg.Config, repo: str, participant: str) -> None:
    """Raise unless ``participant`` may write a change in ``repo`` now: allow-listed, a writing
    harness, opted in by the repo's own entry (``peer_writes``, with ``peer_commands``), and a
    usable cgroup scope on this host.  Checked when a change is asked for and again by every job."""
    if not conf.repo_allowed(repo):
        raise BusError("REPO_NOT_ALLOWED", f"{repo} is not in the agent-bus repo allowlist ({cfg.config_path()})")
    try:
        harness = conf.harness_of(participant)
    except (KeyError, ValueError):
        raise BusError("BAD_REQUEST", f"no participant {participant!r}") from None
    if harness not in WRITERS:
        raise BusError("PEER_WRITE_UNSUPPORTED", f"{participant} runs on {harness}, which can't write a change yet "
                                                 "(Codex only)")
    if participant not in conf.peer_writes(repo):
        raise BusError("PEER_WRITES_OFF", f"{participant} may not write changes in {repo}: its repos entry needs "
                                          f'"peer_writes": ["{participant}"] and "peer_commands": true')
    why = writable.cgroup_problems()
    if why:
        raise BusError("CGROUP_UNAVAILABLE", "writable turns need a cgroup scope of their own: " + "; ".join(why))


def _timeout(timeout_s: float | None) -> float:
    t = TURN_DEFAULT_S if timeout_s is None else float(timeout_s)
    if not 30 <= t <= TURN_MAX_S:
        raise BusError("BAD_REQUEST", f"a change turn's time limit is 30 s to {TURN_MAX_S // 60} minutes")
    return t


def start(bus: Bus, conf: cfg.Config, repo: str, base: str, participant: str, instructions: str,
          timeout_s: float | None = None) -> tuple[dict, dict]:
    """INTERNAL (PR 2): open a change thread on ``base`` in ``repo`` and queue its first job.
    Nothing user-facing calls this yet: PR 3's human-only `agent-bus change start` will, recording
    the human's provenance.  Returns (thread, job); the caller runs or launches the job."""
    if not isinstance(instructions, str) or not instructions.strip():
        raise BusError("BAD_REQUEST", "a change needs instructions")
    real = os.path.realpath(os.path.expanduser(repo))
    check_opt_in(conf, real, participant)
    if not writable.SHA1.fullmatch(base or ""):
        raise BusError("BAD_REQUEST", "the base must be a full SHA-1 commit id")
    ident = writable.repo_identity(real)  # git or colocated jj, SHA-1 (UNSUPPORTED_VCS otherwise)
    if not writable.commit_exists(ident["gitdir"], base):
        raise BusError("REVISION_NOT_FOUND", f"{real} has no commit {base}")
    timeout = _timeout(timeout_s)
    with bus.tx():
        n = bus._one("SELECT COUNT(*) AS n FROM threads WHERE kind='change' AND repo=? AND status IN "
                     "('open','needs_human')", real)["n"]
        if n >= MAX_OPEN_PER_REPO:
            raise BusError("THREAD_LIMIT_REACHED", f"{real} already has {n} open change threads (at most "
                                                   f"{MAX_OPEN_PER_REPO}): finish or cancel one first")
        t = bus.create_thread("change", instructions, [participant], HUMAN, repo=real,
                              refs={"base": base, "participant": participant})
        job, _ = bus.create_job(t["id"], "change", {"instructions": instructions, "timeout_s": timeout}, None)
    return bus.thread(t["id"]), job


def revise(bus: Bus, conf: cfg.Config, thread_id: str, instructions: str,
           timeout_s: float | None = None) -> dict:
    """INTERNAL (PR 2): queue a revision of change thread ``thread_id`` (PR 3's `agent-bus change
    revise`).  At most MAX_REVISIONS per thread (THREAD_LIMIT_REACHED after).  Returns the job."""
    if not isinstance(instructions, str) or not instructions.strip():
        raise BusError("BAD_REQUEST", "a revision needs instructions")
    t = bus.thread(thread_id)
    if t["kind"] != "change":
        raise BusError("BAD_REQUEST", f"{thread_id} isn't a change thread")
    if t["status"] not in ("open", "needs_human"):
        raise BusError("THREAD_CLOSED", f"{thread_id} is {t['status']}")
    check_opt_in(conf, t["repo"], t["refs"]["participant"])
    timeout = _timeout(timeout_s)
    with bus.tx():
        done = sum(1 for j in bus.jobs(thread_id) if j["kind"] == "change") - 1
        if done >= MAX_REVISIONS:
            raise BusError("THREAD_LIMIT_REACHED", f"{thread_id} has had {MAX_REVISIONS} revisions, the most a change "
                                                   "thread may have")
        if bus.active_job(thread_id):
            raise BusError("THREAD_BUSY", f"{thread_id} already has a change job running")
        bus.transition(thread_id, "open", ("open", "needs_human"))
        job, _ = bus.create_job(thread_id, "change", {"instructions": instructions, "timeout_s": timeout,
                                                       "revision": True}, None)
    return job


# ------------------------------------------------------------------ the contained run

def contained_run(ad, ws: str, prompt: str, timeout: float, emit, *, tag: str, path: str | None,
                  unquiet: list[str], note=lambda text: None, scopes: list[dict] | None = None, **kw):
    """One run of a writable turn's CLI in workspace ``ws``, the only path its commands may write
    (``CodexAdapter.command_args`` with ``writable``: its commands' files capped in size too):
    contained in a systemd scope and a cgroup namespace of its own (``writable.contained_command``),
    and that scope emptied (``writable.quiesce``: cgroup.kill, then populated 0) as soon as the run
    returns, whatever happened, before anything else reads or changes the workspace.  A scope that
    won't empty, or a run that never got contained, is added to ``unquiet``: nothing may then be
    captured.  The worker (``Worker.run_writable``, after the launch gate) and `doctor --live`
    (``livecheck``) both run a writable turn through this.  ``scopes``: filled with each run's
    {"unit", "cgroup", "populated": whether anything still ran in it when the CLI's run ended}."""
    seen: list[dict] = [] if scopes is None else scopes

    def contain(pid: int, unit: str) -> bool:
        d = writable.scope_dir(pid, unit)
        if d is None:
            unquiet.append(f"{unit}: never seen")
            return False
        seen.append({"unit": unit, "cgroup": d, "populated": None})
        if writable.contained(pid, unit) is None:
            return False
        note(f"{ad.participant}'s CLI runs in {unit}.scope, in a cgroup namespace of its own")
        return True

    ad.commands = {"copy": ws, "network": ad.web_search, "tag": tag, "path": path, "slot": None, "on_spawn": None,
                   "writable": True, "contain": contain}
    try:
        return ad.run(prompt, ws, timeout, emit, peer_tag=tag, **kw)
    finally:
        ad.commands = None
        for sc in seen:
            sc["populated"] = writable.populated(sc["cgroup"])
            if not writable.quiesce(sc["cgroup"], QUIESCE_S):
                unquiet.append(sc["cgroup"])


# ------------------------------------------------------------------ the job

def _posted(bus: Bus, thread_id: str) -> list[dict]:
    return [p for p in bus.publications(thread_id) if p["state"] == "posted"]


def _refuse(w, why: str, code: str, park: bool = True) -> None:
    """Fail the job with ``code`` and tell the thread; ``park``: the thread waits for the human."""
    with w.fenced():
        if park:
            w.bus.transition(w.thread_id, "needs_human", ("open",))
        w.bus_post(SYSTEM, f"Change not run: {why}", kind="status")
        w.bus.finish_job(w.job["id"], "failed", w.owner, f"{code}: {why}")
    w.event("error", f"change refused: {why}")


class Refused(Exception):
    """The change job was refused and already reported (the worker returns at once)."""


def run(w) -> None:
    """The change job: check, make or rebuild the workspace, run one contained Codex turn in it,
    quiesce, publish.  ``w``: the Worker holding the job."""
    bus, conf, tid = w.bus, w.config, w.thread_id
    t = w.thread()
    refs = t["refs"] or {}
    participant, base, repo = refs.get("participant"), refs.get("base"), t["repo"]
    params = w.job["params"]
    try:
        check_opt_in(conf, repo, participant)
        if cfg.checkout_state(repo) != "present":
            raise BusError("BAD_REQUEST", f"the checkout {repo} is gone or replaced")
        timeout = _timeout(params.get("timeout_s"))
    except BusError as e:
        _refuse(w, e.message, e.code)
        raise Refused() from None
    posted = _posted(bus, tid)
    last = posted[-1] if posted else None
    session = bus.peer_session(tid, participant)
    rebuilt = ""
    rec = bus.workspace(tid)
    if rec is not None:
        try:
            writable.verify_workspace(rec)
        except BusError as e:
            if e.code != "WORKSPACE_GONE":
                _refuse(w, e.message, e.code)
                raise Refused() from None
            if not writable.remove_workspace(bus, tid):
                _refuse(w, f"{tid}'s workspace is gone, and its record couldn't be cleared", "WORKSPACE_GONE")
                raise Refused() from None
            rec = None
    if rec is None:
        # The first job, or a workspace gone or discarded since (lessons of #344, #345): made again
        # from the last published proposal, whose session is resumed with a notice; with none
        # published, from the base in a fresh session.
        content = last["commit_id"] if last else None
        if last is None:
            session = None
        elif session:
            rebuilt = prompts.CHANGE_REBUILT.format(ref=last["ref"])
        snap = snapshot.ensure(repo, tid, base, content or base, conf.max_snapshot_bytes, cancelled=w.cancelled)
        try:
            rec = writable.make_workspace(bus, conf, tid, repo, base, snap, content=content)
        except BusError as e:
            _refuse(w, e.message, e.code)
            raise Refused() from None
        finally:
            snapshot.release(snap.hold)
        w.event("workspace", f"workspace made from {content or base}" + (" (rebuilt)" if content else ""))
    if session:
        # Before Codex reads any project config there (design: "Before every resume").
        changed = writable.codex_config_changes(rec)
        if changed:
            _refuse(w, "the participant changed .codex/ in its workspace (" + "; ".join(changed[:5])
                    + "), which Codex would read as project config on a resume. Cancel the thread.",
                    "WORKSPACE_REFUSED")
            raise Refused() from None
    n = len(bus.publications(tid)) + 1
    common = {"participant": participant, "base": base, "ref": f"refs/agent-bus/{tid}/{n}", "n": n,
              "limit": f"{round(timeout / 60)} minutes" if timeout >= 120 else f"{round(timeout)} seconds",
              "rebuilt": rebuilt, "instructions": params["instructions"],
              "tools": w.commands_tools(participant), "network": w.commands_network(participant),
              "ws": rec["path"]}
    if params.get("revision") and session:
        prompt = prompts.CHANGE_REVISE.format(**common)
    else:
        prompt = prompts.CHANGE_START.format(**common)
    earlier = [j["params"]["instructions"] for j in bus.jobs(tid) if j["kind"] == "change" and j["id"] != w.job["id"]]
    fresh = (prompts.CHANGE_FRESH.format(**common, earlier="\n\n".join(earlier) or "(none)")
             if params.get("revision") else prompt)
    with writable.ws_lock(tid) as mine:
        if not mine:
            # Another holder (a prune, a sweep): retried by `agent-bus resume`.
            _refuse(w, f"{tid}'s workspace is in use; retry with `agent-bus resume {tid}`", "THREAD_BUSY")
            raise Refused()
        try:
            writable.verify_workspace(rec)
        except BusError as e:
            _refuse(w, e.message, e.code)
            raise Refused() from None
        w.change_ws, w.unquiet = rec["path"], []
        try:
            res = w.turn(participant, prompt, resume=bool(session), fresh_prompt=fresh, timeout=timeout)
        finally:
            w.change_ws = None
        if w.unquiet:
            # Nothing is captured while anything the turn started may still write (design: a scope
            # that won't empty parks the thread).
            with w.fenced():
                bus.transition(tid, "needs_human", ("open",))
                w.bus_post(SYSTEM, f"{participant}'s change turn ended, but its processes could not all be "
                                   f"stopped ({', '.join(w.unquiet)}), so nothing was captured. Look at them, "
                                   f"then cancel the thread.", kind="status")
            return
        w.check()  # a cancelled job publishes nothing (and Bus.begin_publication refuses a late one)
        if not (res.ok or res.timed_out):
            w.system(f"{participant}'s change turn failed ({res.error or 'no reply'}); nothing was published. Its "
                     f"workspace is kept: revise to try again, or cancel the thread.")
            return
        outcome = writable.TurnOutcome(reply=res.text or "", partial=bool(res.timed_out),
                                       partial_reason="the turn hit its time limit" if res.timed_out else None,
                                       usage=res.usage or {}, session_id=res.external_id)
        try:
            writable.publish(bus, w.job["id"], tid, participant, outcome, conf.max_snapshot_bytes, locked=True)
        except writable.CaptureRefused as e:
            if e.code == "WORKSPACE_TOO_LARGE":
                # Discarded (design: "Size"); the next revision rebuilds it from the last proposal.
                gone = writable._remove_locked(bus, tid)
                w.system(f"{participant}'s change wasn't published: {e.message}. Its workspace was "
                         + ("discarded" if gone else "to be discarded, but couldn't be")
                         + "; a revision starts again from the last published change"
                         + (f" ({last['ref']})." if last else " (none: the base)."))
            else:
                w.system(f"{participant}'s change wasn't published: {e.message}. Its workspace is kept: revise to "
                         "fix it, or cancel the thread.")
            return
        except BusError as e:
            if e.code == "CANCELLED":
                w.check()
                return
            raise
