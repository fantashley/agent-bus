"""Codex writable turns (#17 stage 2, PR 2 of 3; docs/design/writable-participants.md).

A change thread's job runs one Codex turn in the thread's workspace (``writable``'s substrate,
PR 1), contained in a systemd scope and a cgroup namespace of its own; once the turn ends, the
scope is emptied (``writable.quiesce``) and only then is the workspace committed and published as
``refs/agent-bus/<thread>/<n>`` (``writable.publish``).  A revision resumes the same session in
the same workspace and publishes n + 1, again on the base.

- ``start``, ``revise``, ``import_change`` and ``prune`` are the human-only `agent-bus change`
  commands (PR 3): each needs the human's provenance (HUMAN_ONLY otherwise), which only the CLI
  sets, and records it.  No MCP tool starts or revises a change.
- ``provenance`` and ``check_self_review`` serve ``request_review``: a review of a proposal's
  commit records which proposal it is, and its participant can't be its only reviewer.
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
from .peers import TurnResult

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


def _human(bus: Bus, what: str) -> None:
    """Starting and revising a change need the human's provenance (design "Interface"): only the
    human CLI sets it (``cli.main``, after its guard), and no MCP tool calls these."""
    if bus.human_provenance is None:
        raise BusError("HUMAN_ONLY", f"only the human user can {what} a change (`agent-bus change {what}`)")


def start(bus: Bus, conf: cfg.Config, repo: str, base: str, participant: str, instructions: str,
          timeout_s: float | None = None) -> tuple[dict, dict]:
    """Open a change thread on ``base`` in ``repo`` and queue its first job: `agent-bus change
    start`, human-only (HUMAN_ONLY without the human's provenance, which is recorded with the
    thread).  Returns (thread, job); the caller runs or launches the job."""
    _human(bus, "start")
    if not isinstance(instructions, str) or not instructions.strip():
        raise BusError("BAD_REQUEST", "a change needs instructions")
    if cfg.is_remote(participant):
        raise BusError("REMOTE_REPO_UNSUPPORTED", f"{participant} is on another machine: a change is written by "
                                                  "one of this machine's participants")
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
        bus.record_human_action(t["id"], detail={"change": "start", "job": job["id"]})
    return bus.thread(t["id"]), job


def revise(bus: Bus, conf: cfg.Config, thread_id: str, instructions: str,
           timeout_s: float | None = None) -> dict:
    """Queue a revision of change thread ``thread_id``: `agent-bus change revise`, human-only like
    ``start``.  At most MAX_REVISIONS per thread (THREAD_LIMIT_REACHED after).  Returns the job."""
    _human(bus, "revise")
    if not isinstance(instructions, str) or not instructions.strip():
        raise BusError("BAD_REQUEST", "a revision needs instructions")
    t = bus.thread(thread_id)
    if t["kind"] != "change":
        raise BusError("BAD_REQUEST", f"{thread_id} isn't a change thread")
    check_opt_in(conf, t["repo"], t["refs"]["participant"])
    timeout = _timeout(timeout_s)
    with bus.tx():
        # The status is checked, and changed, in the transaction that creates the job: a cancel or
        # resolve that wins the race leaves no job behind (codex-8 on #375).
        status = bus.thread(thread_id)["status"]
        if status not in ("open", "needs_human"):
            raise BusError("THREAD_CLOSED", f"{thread_id} is {status}")
        if counted_jobs(bus, thread_id) > MAX_REVISIONS:
            raise BusError("THREAD_LIMIT_REACHED", f"{thread_id} has had {MAX_REVISIONS} revisions, the most a change "
                                                   "thread may have")
        if bus.active_job(thread_id):
            raise BusError("THREAD_BUSY", f"{thread_id} already has a change job running")
        if not bus.transition(thread_id, "open", ("open", "needs_human")):
            raise BusError("THREAD_CLOSED", f"{thread_id} is no longer open")
        job, _ = bus.create_job(thread_id, "change", {"instructions": instructions, "timeout_s": timeout,
                                                       "revision": True}, None)
        bus.record_human_action(thread_id, detail={"change": "revise", "job": job["id"]})
    return job


NOT_RUN = "not run: "


def counted_jobs(bus: Bus, thread_id: str) -> int:
    """The thread's change jobs that count toward its limit: all but those refused before their
    turn could run (``_refuse``: e.g. the workspace lock was busy), which can just be asked for
    again (codex-9 on #375)."""
    return sum(1 for j in bus.jobs(thread_id) if j["kind"] == "change"
               and not (j["status"] == "failed" and (j["error"] or "").startswith(NOT_RUN)))


# ------------------------------------------------------------------ the contained run

def contained_run(ad, ws: str, prompt: str, timeout: float, emit, *, tag: str, path: str | None,
                  unquiet: list[str], note=lambda text: None, scopes: list[dict] | None = None,
                  ledger: tuple[Bus, str, str] | None = None, precheck=None, **kw):
    """One run of a writable turn's CLI in workspace ``ws``, the only path its commands may write
    (``CodexAdapter.command_args`` with ``writable``: its commands' files capped in size too):
    contained in a systemd scope and a cgroup namespace of its own (``writable.contained_command``),
    and that scope emptied (``writable.quiesce``: cgroup.kill, then populated 0) as soon as the run
    returns, whatever happened, before anything else reads or changes the workspace.  A scope that
    won't empty, or a run that never got contained, is added to ``unquiet``: nothing may then be
    captured.  The worker (``Worker.run_writable``, after the launch gate) and `doctor --live`
    (``livecheck``) both run a writable turn through this.  ``scopes``: filled with each run's
    {"unit", "cgroup", "populated": whether anything still ran in it when the CLI's run ended}.

    ``ledger``: (bus, thread, job) to record each scope in before its CLI is launched, forgotten
    once seen empty (``writable.settle_scopes`` empties what a dead worker left).  No run starts
    once an earlier one's scope didn't empty (codex-2 on #375), nor when ``precheck`` (called
    right before each launch) says why not: a change job's check of ``.codex/`` (codex-7)."""
    if unquiet:
        return TurnResult(ok=False, refused=True, launched=False,
                          error="PEER_SETUP: an earlier run's processes didn't all stop; no other run starts")
    why = precheck() if precheck is not None else None
    if why:
        return TurnResult(ok=False, refused=True, launched=False, error=why)
    seen: list[dict] = [] if scopes is None else scopes

    def record(unit: str) -> None:
        if ledger is not None:
            ledger[0].add_scope(unit, ledger[1], ledger[2])

    def contain(pid: int, unit: str) -> bool:
        d = writable.scope_dir(pid, unit)
        if d is None:
            unquiet.append(f"{unit}: never seen")
            return False
        seen.append({"unit": unit, "cgroup": d, "populated": None})
        if ledger is not None:
            ledger[0].set_scope_cgroup(unit, d)
        if writable.contained(pid, unit) is None:
            return False
        note(f"{ad.participant}'s CLI runs in {unit}.scope, in a cgroup namespace of its own")
        return True

    def stop_scope() -> bool:
        # From the turn's watchdog, as soon as it ends the turn (time limit, cancel, the CLI gone):
        # nothing left in the scope may hold the CLI's stdout open (codex-1 on #375).  False: one
        # didn't empty, and the read stops without waiting for EOF.
        quiet = True
        for sc in list(seen):
            if sc["populated"] is None:
                sc["populated"] = writable.populated(sc["cgroup"])
            quiet = writable.quiesce(sc["cgroup"], QUIESCE_S) and quiet
        return quiet

    ad.commands = {"copy": ws, "network": ad.web_search, "tag": tag, "path": path, "slot": None, "on_spawn": None,
                   "writable": True, "contain": contain, "record_scope": record, "stop_scope": stop_scope}
    try:
        return ad.run(prompt, ws, timeout, emit, peer_tag=tag, **kw)
    finally:
        ad.commands = None
        for sc in seen:
            if sc["populated"] is None:
                sc["populated"] = writable.populated(sc["cgroup"])
            if writable.quiesce(sc["cgroup"], QUIESCE_S):
                if ledger is not None:
                    ledger[0].forget_scope(sc["unit"])
            else:
                unquiet.append(sc["cgroup"])


# ------------------------------------------------------------------ the job

def _posted(bus: Bus, thread_id: str) -> list[dict]:
    return [p for p in bus.publications(thread_id) if p["state"] == "posted"]


def _refuse(w, why: str, code: str, park: bool = True) -> None:
    """Fail the job with ``code`` before its turn ran (it doesn't count toward the thread's
    revisions: ``counted_jobs``) and tell the thread; ``park``: the thread waits for the human."""
    with w.fenced():
        if park:
            w.bus.transition(w.thread_id, "needs_human", ("open",))
        w.bus_post(SYSTEM, f"Change not run: {why}", kind="status")
        w.bus.finish_job(w.job["id"], "failed", w.owner, f"{NOT_RUN}{code}: {why}")
    w.event("error", f"change refused: {why}")


class Refused(Exception):
    """The change job was refused and already reported (the worker returns at once)."""


def _codex_config_refusal(rec: dict) -> str | None:
    changed = writable.codex_config_changes(rec)
    if not changed:
        return None
    return ("WORKSPACE_REFUSED: the workspace's .codex/ differs from the base's (" + "; ".join(changed[:5])
            + "), which Codex would read as project config. Cancel the thread.")


def run(w) -> None:
    """The change job: check, make or rebuild the workspace, run one contained Codex turn in it,
    quiesce, publish.  ``w``: the Worker holding the job.

    All of it with the thread's workspace lock held: first every scope an earlier turn left is
    emptied (``writable.settle_scopes``) and every publication a dead worker left is finished
    (``writable.recover_publications``), before anything else reads or changes the workspace; a
    job whose own publication was begun (a reclaimed job) only finishes it, and runs no turn."""
    bus, conf, tid = w.bus, w.config, w.thread_id
    t = w.thread()
    refs = t["refs"] or {}
    participant, base, repo = refs.get("participant"), refs.get("base"), t["repo"]
    params = w.job["params"]

    def refuse(why: str, code: str) -> None:
        _refuse(w, why, code)
        raise Refused()

    try:
        check_opt_in(conf, repo, participant)
        if cfg.checkout_state(repo) != "present":
            raise BusError("BAD_REQUEST", f"the checkout {repo} is gone or replaced")
        timeout = _timeout(params.get("timeout_s"))
    except BusError as e:
        refuse(e.message, e.code)
    with writable.ws_lock(tid) as mine:
        if not mine:
            # A sweep or prune holds it: the job can just be asked for again (it doesn't count).
            refuse(f"{tid}'s workspace was in use (a sweep or prune); ask for the revision again, which doesn't "
                   "count toward the thread's revisions", "THREAD_BUSY")
        left = writable.settle_scopes(bus, tid, QUIESCE_S)
        if left:
            refuse(f"processes of an earlier turn still run ({', '.join(left)}), so nothing may use the workspace. "
                   "Look at them, then cancel the thread.", "WORKSPACE_REFUSED")
        problems = writable.recover_publications(bus, tid, conf.max_snapshot_bytes)
        if problems:
            refuse("an earlier turn's change couldn't be published: " + "; ".join(problems), "WORKSPACE_REFUSED")
        own = bus.publication(w.job["id"])
        if own is not None:
            # This job's turn already ran, and a worker that died since began publishing it: what
            # that came to is the job's answer; no second turn runs (codex-3 on #375).
            if own["state"] != "posted":
                w.system(f"{participant}'s change wasn't published: {own['refusal'] or 'its capture was refused'}.")
            return
        _turn_locked(w, conf, tid, repo, base, participant, params, timeout, refuse)


def _turn_locked(w, conf, tid, repo, base, participant, params, timeout, refuse) -> None:
    bus = w.bus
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
                refuse(e.message, e.code)
            if not writable._remove_locked(bus, tid):
                refuse(f"{tid}'s workspace is gone, and its record couldn't be cleared", "WORKSPACE_GONE")
            rec = None
    if rec is not None:
        # Kept from an earlier job: still under the writable root as configured now (codex-4 on #375).
        try:
            root = writable.check_root(conf, checkout=repo)
        except BusError as e:
            refuse(e.message, e.code)
        if not writable._within(os.path.realpath(rec["tdir"]), root):
            refuse(f"{tid}'s workspace, {rec['tdir']}, isn't under writable_root as configured now ({root}). "
                   "Cancel the thread (its workspace is then removed).", "WORKSPACE_REFUSED")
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
            rec = writable.make_workspace(bus, conf, tid, repo, base, snap, content=content, locked=True)
        except BusError as e:
            refuse(e.message, e.code)
        finally:
            snapshot.release(snap.hold)
        w.event("workspace", f"workspace made from {content or base}" + (" (rebuilt)" if content else ""))
    try:
        writable.verify_workspace(rec)
    except BusError as e:
        refuse(e.message, e.code)
    # Before Codex reads any project config there; checked again right before every run of the CLI.
    why = _codex_config_refusal(rec)
    if why:
        refuse(why.split(": ", 1)[1], "WORKSPACE_REFUSED")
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
    w.change_ws, w.change_rec, w.unquiet = rec["path"], rec, []
    try:
        res = w.turn(participant, prompt, resume=bool(session), fresh_prompt=fresh, timeout=timeout)
    finally:
        w.change_ws = w.change_rec = None
    if w.unquiet:
        # Nothing is captured while anything the turn started may still write (design: a scope
        # that won't empty parks the thread); its record stays for settle_scopes.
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
    except BusError as e:
        if e.code == "CANCELLED":
            w.check()
            return
        raise


# ------------------------------------------------------------------ handing it back (PR 3)

def _change_thread(bus: Bus, thread_id: str) -> dict:
    t = bus.thread(thread_id)
    if t["kind"] != "change":
        raise BusError("BAD_REQUEST", f"{thread_id} isn't a change thread")
    return t


def import_change(bus: Bus, thread_id: str, n: int | None = None) -> dict:
    """`agent-bus change import <thread> [n]` (human-only): a local branch ``agent-bus/<thread>-<n>``
    at proposal ``n``'s commit (the last published one by default), created only: an existing
    branch of that name is refused, never moved.  In a colocated jj repo, jj imports it as a
    bookmark at its next command.  Nothing else changes.  Returns {"branch", "commit", "n",
    "created"} (``created`` False: the branch already held that commit)."""
    _human(bus, "import")
    _change_thread(bus, thread_id)
    posted = _posted(bus, thread_id)
    if not posted:
        raise BusError("BAD_REQUEST", f"{thread_id} has no published change to import")
    if n is None:
        pub = posted[-1]
    else:
        pub = next((p for p in posted if p["n"] == n), None)
        if pub is None:
            raise BusError("BAD_REQUEST", f"{thread_id} has no published change {n} (published: "
                                          f"{', '.join(str(p['n']) for p in posted)})")
    writable._verify_gitdir(pub)
    if not writable.commit_exists(pub["gitdir"], pub["commit_id"]):
        raise BusError("CHANGE_PRUNED", f"{pub['ref']} was pruned and its commit {pub['commit_id']} is gone")
    branch = f"agent-bus/{thread_id}-{pub['n']}"
    how = writable.create_branch(pub["gitdir"], "refs/heads/" + branch, pub["commit_id"])
    if how == "conflict":
        raise BusError("BAD_REQUEST", f"a branch {branch} already exists at another commit (or can't be made); "
                                      "it is never moved. Delete or rename it, or use the commit id: "
                                      f"git switch -c <name> {pub['commit_id']}")
    bus.record_human_action(thread_id, detail={"change": "import", "n": pub["n"], "branch": branch,
                                               "commit": pub["commit_id"]})
    return {"branch": branch, "commit": pub["commit_id"], "n": pub["n"], "created": how == "created"}


def prune(bus: Bus, older_than_s: float = 0.0) -> dict:
    """`agent-bus change prune [--older-than]` (human-only): ``writable.prune``, which deletes the
    refs of closed change threads but never one an open review uses, and keeps the records."""
    _human(bus, "prune")
    if older_than_s < 0:
        raise BusError("BAD_REQUEST", "--older-than can't be negative")
    out = writable.prune(bus, older_than_s)
    bus.record_human_action(None, detail={"change": "prune", "older_than_s": older_than_s,
                                          "deleted_refs": out["deleted_refs"]})
    return out


def listing(bus: Bus) -> list[dict]:
    """Every change thread, newest first: its state, published proposals and workspace."""
    out = []
    for row in bus._all("SELECT id FROM threads WHERE kind='change' ORDER BY created_at DESC"):
        t = bus.thread(row["id"])
        rec = bus.workspace(t["id"])
        out.append({"thread": t["id"], "status": t["status"], "repo": t["repo"],
                    "participant": (t["refs"] or {}).get("participant"), "base": (t["refs"] or {}).get("base"),
                    "workspace": rec["path"] if rec else None,
                    "proposals": [{"n": p["n"], "ref": p["ref"], "commit": p["commit_id"], "state": p["state"],
                                   "partial": bool(p["partial"]), "pruned": p["pruned_at"] is not None}
                                  for p in bus.publications(t["id"])]})
    return out


# ------------------------------------------------------------------ reviewing it (PR 3)

def provenance(bus: Bus, commit: str, change_thread: str | None = None) -> dict | None:
    """A review's provenance by commit (design "Reviewing it"): the change proposal whose commit is
    ``commit``, looked up whether or not the request names it, as {"thread", "n", "ref",
    "participant", "base", "job_id"}; None for any other commit.  By commit id alone, in any
    repository (``Bus.publication_by_commit``, codex-1 on #376).  An explicit ``change_thread``
    must be that proposal's thread (BAD_REQUEST otherwise).

    A commit whose publication isn't settled (its ref may already exist, its change_proposal not
    yet posted, maybe never if its worker died) is refused (CHANGE_UNPUBLISHED) rather than
    reviewed without its provenance (codex-2 on #376).  Call it inside the transaction that pins
    the review: the publication's ``posted`` and its message commit in one transaction of their own.

    Any other commit ``build_commit`` made (``Bus.capture``: its id is recorded before the commit
    object is written) that isn't a posted proposal is refused too: the publication records its
    id only later, and no lookup of the repository is needed to know it (codex-2, second and third
    passes)."""
    if change_thread is not None and (not isinstance(change_thread, str) or not change_thread.strip()):
        raise BusError("BAD_REQUEST", "change_thread must be a change thread's id")
    pub = bus.publication_by_commit(commit)
    if pub is not None and pub["state"] != "posted":
        raise BusError("CHANGE_UNPUBLISHED", f"head {commit[:12]} is change {pub['n']} of {pub['thread_id']}, which "
                                             "agent-bus hasn't finished publishing: wait for its change_proposal on "
                                             "that thread, then request the review again")
    cap = bus.capture(commit) if pub is None else None
    if cap is not None:
        raise BusError("CHANGE_UNPUBLISHED", f"head {commit[:12]} is a commit agent-bus made for change {cap['n']} "
                                             f"of {cap['thread_id']}, which isn't a published change proposal (yet): "
                                             "wait for its change_proposal on that thread, then request the review "
                                             "again")
    if change_thread is not None:
        if pub is None:
            raise BusError("BAD_REQUEST", f"head {commit[:12]} isn't a published change proposal, so it can't be "
                                          f"one of {change_thread}'s; leave change_thread out")
        if pub["thread_id"] != change_thread:
            raise BusError("BAD_REQUEST", f"head {commit[:12]} is change proposal {pub['n']} of {pub['thread_id']}, "
                                          f"not of {change_thread}")
    if pub is None:
        return None
    return {"thread": pub["thread_id"], "n": pub["n"], "ref": pub["ref"], "participant": pub["participant"],
            "base": pub["base"], "job_id": pub["job_id"]}


def review_provenance(bus: Bus, commit: str, change_thread: str | None, reviewers: list[str]) -> dict | None:
    """``provenance`` and ``check_self_review`` for a review of ``commit`` by the required
    ``reviewers`` (all of them, on a review of several), in the caller's transaction."""
    prov = provenance(bus, commit, change_thread)
    check_self_review(prov, reviewers)
    return prov


def check_self_review(prov: dict | None, reviewers: list[str]) -> None:
    """SELF_REVIEW when the change's participant would be its only required reviewer: a review of
    its own commit counts only with a distinct reviewer's approval also required for that head."""
    if prov is None or prov["participant"] not in reviewers:
        return
    if any(r != prov["participant"] for r in reviewers):
        return
    raise BusError("SELF_REVIEW", f"head {prov['ref']} was written by {prov['participant']}, which can't be its "
                                  "only reviewer: pick another reviewer, or require another one's approval too "
                                  f"(reviewers=[\"{prov['participant']}\", ...])")


# What the review prompt quotes of a proposal's instructions (each, and in all).
NOTE_EACH = 4000
NOTE_TOTAL = 12000


def review_note(bus: Bus, prov: dict) -> str:
    """prompts.REVIEW_CHANGE for a review whose head is proposal ``prov``: the instructions of
    every change job on its thread up to the one that published it, oldest first, those refused
    before their turn ran left out, each fenced as data from the human user."""
    try:
        jobs = bus.jobs(prov["thread"])
    except BusError:
        jobs = []
    texts: list[str] = []
    for j in jobs:
        if j["kind"] != "change" or (j["status"] == "failed" and (j["error"] or "").startswith(NOT_RUN)):
            continue
        texts.append(str((j["params"] or {}).get("instructions") or "").strip())
        if j["id"] == prov["job_id"]:
            break
    out, used, cut = [], 0, 0
    for text in texts:
        if used >= NOTE_TOTAL:
            cut += 1
            continue
        piece = text[:min(NOTE_EACH, NOTE_TOTAL - used)]
        if len(piece) < len(text):
            piece += f"\n[... cut: {len(text) - len(piece)} more characters]"
        used += len(piece)
        out.append(prompts.wrap_peer(HUMAN, piece))
    shown = f"the first {len(out)} of {len(texts)}" if cut else f"{len(out)} in all"
    return prompts.REVIEW_CHANGE.format(n=prov["n"], thread=prov["thread"], ref=prov["ref"],
                                        participant=prov["participant"], base=prov["base"], shown=shown,
                                        instructions="\n".join(out) or "(none recorded)")
