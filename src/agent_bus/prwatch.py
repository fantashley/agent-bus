"""`agent-bus pr watch` (#151, stage 3): opt-in push watching for a pull request under review.

`agent-bus pr watch <url>` turns it on for one pull request; a detached, single-instance
`agent-bus pr watch-loop` then polls GitHub for it, read-only, every ``interval_s``:

- a new head (or base branch) starts a cooldown, and every further push restarts it, so a burst
  of pushes is reviewed once, at the head the author settled on;
- once that head has been the PR's head for ``cooldown_s``, the watcher runs what
  `agent-bus pr update` runs (relays the author's replies, requests the follow-up review), for
  that head only. It never asks for a same-head pushback, and it waits while a review pass is
  running or failed, while a post is unfinished, or while the thread needs the human;
- once every reviewer has a verdict on the latest pass, it writes the draft `agent-bus pr draft`
  would (local files only, never over an existing one) and shows it in `agent-bus pr list`.

It never posts: `agent-bus pr post <url> --approved <digest>`, with the digest of a draft the human
user approved, stays the only way anything reaches GitHub.  Its follow-ups are requested by
PR_WATCH, never as the human.  Watching stops when the PR is merged or closed, when its
review is finished, or with `agent-bus pr watch <url> --off`.  Both actions happen under the PR's
lock, after checking again that the watch is still on, so neither follows a stop.  A draft
ready to read shows in `agent-bus threads` and as a ``PR_DRAFT`` line in `agent-bus stream` too,
and a post that didn't finish in `agent-bus threads` (see attention).

The cooldown lives in the ``pr_watches`` table, not in the loop, so a restarted loop carries on
where the last one stopped.  After a reboot, the human's next `agent-bus` command in their own
terminal starts it again (see ensure_loop_quietly; never from an agent's shell, nor the MCP
server), as `agent-bus pr watch <url>` and `agent-bus pr review --watch` do.  Each watch is
polled at most once per interval, never more often than ``MIN_INTERVAL_S``, and a failing one backs
off; every `gh` and `git` call has a timeout, and the loop exits once nothing is watched.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import config as cfg
from . import procinfo
from . import prbridge as pb
from .db import PR_WATCH, Bus, BusError

MIN_INTERVAL_S = 60
DEFAULT_INTERVAL_S = 300
MIN_COOLDOWN_S = 60
DEFAULT_COOLDOWN_S = 600
MAX_S = 86400
# A watch whose polls keep failing waits longer each time, up to this.
MAX_BACKOFF_S = 3600
# The loop looks for newly due watches at least this often (one started meanwhile, say).
RESCAN_S = 60


def bounded(value: float | None, default: float, low: float, what: str) -> float:
    if value is None:
        return default
    if not low <= value <= MAX_S:
        raise pb.Fail(f"--{what} must be between {low} and {MAX_S} seconds, not {value:g}")
    return float(value)


def row(bus: Bus, store: pb.Store) -> dict | None:
    r = bus._one("SELECT * FROM pr_watches WHERE host=? AND repo=? AND pr=?", store.host, store.repo, store.pr)
    return dict(r) if r else None


def set_fields(bus: Bus, store: pb.Store, gen: int, **fields) -> None:
    """Update the watch a poll started on: once it was stopped, or changed by `pr watch` (which
    moves ``gen`` on), what an older poll found changes nothing."""
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    with bus.tx():
        bus.conn.execute(f"UPDATE pr_watches SET {cols} WHERE host=? AND repo=? AND pr=? AND enabled=1 AND gen=?",
                         (*fields.values(), store.host, store.repo, store.pr, gen))


def stop(bus: Bus, store: pb.Store, why: str, gen: int | None = None) -> None:
    """Stop watching (the row stays, to show why); from a poll, only the watch it started on."""
    with bus.tx():
        bus.conn.execute("UPDATE pr_watches SET enabled=0, status=?, gen=gen+1, updated_at=? WHERE host=? AND repo=?"
                         " AND pr=? AND (? IS NULL OR gen=?)",
                         (f"stopped: {why}", time.time(), store.host, store.repo, store.pr, gen, gen))


# ------------------------------------------------------------------ the human's commands


def cmd_watch(bus: Bus, url: str, off: bool = False, interval: float | None = None,
              cooldown: float | None = None, thread: str | None = None) -> str:
    """Turn watching on (or ``off``).  ``thread``: only if the PR's review is still that one
    (`pr review --watch`, which started it a moment ago under the lock this takes again)."""
    store = pb.Store.of(bus, url)
    if off:
        with store.lock():  # not while the watcher acts on it: nothing follows the stop
            old = row(bus, store)
            if not old or not old["enabled"]:
                return f"{store.label} isn't being watched"
            stop(bus, store, "turned off with `agent-bus pr watch --off`")
        review = store.row()
        bus.record_human_action(review["thread_id"] if review else None, detail={"pr": store.label, "watch": "off",
                                                                                 "actor": pb.actor(bus)})
        return f"stopped watching {store.label}"
    with store.lock():  # not while the watcher acts on it: an action never uses older settings
        review = store.row()
        if review is None:
            store.load()  # raises: not under review
        if review["finished_at"]:
            raise pb.Fail(f"the review of {store.label} was finished: there's nothing to watch")
        if thread is not None and review["thread_id"] != thread:
            raise pb.Fail(f"{store.label} is now reviewed on {review['thread_id']}, not {thread}: not watching it")
        old = row(bus, store)
        interval = bounded(interval, old["interval_s"] if old else DEFAULT_INTERVAL_S, MIN_INTERVAL_S, "interval")
        cooldown = bounded(cooldown, old["cooldown_s"] if old else DEFAULT_COOLDOWN_S, MIN_COOLDOWN_S, "cooldown")
        now = time.time()
        enable(bus, store, interval, cooldown, now)
    bus.record_human_action(review["thread_id"], detail={"pr": store.label, "watch": "on", "actor": pb.actor(bus),
                                                         "interval_s": interval,
                                                         "cooldown_s": cooldown})
    try:
        spawn_loop(bus)
    except OSError as e:  # the watch is on: the human's next command starts its loop (ensure_loop_quietly)
        raise pb.Fail(f"watching {store.label} is on, but its watcher couldn't be started ({e}): run "
                      f"`agent-bus pr watch {store.url}` again") from e
    return (f"watching {store.label}: polled every {interval:g}s; a new head is reviewed once it has been "
            f"unchanged for {cooldown:g}s, and its draft written once every reviewer has a verdict. Nothing is "
            f"posted: `agent-bus pr list` shows the drafts. Stop with `agent-bus pr watch {store.url} --off`")


def enable(bus: Bus, store: pb.Store, interval: float, cooldown: float, now: float) -> None:
    with bus.tx():
        # A watch that is on keeps the cooldown under way (its loop may only have died); one
        # turned on again starts afresh, since nobody watched the head meanwhile.  It polls at once.
        bus.conn.execute(
            "INSERT INTO pr_watches (host, repo, pr, enabled, interval_s, cooldown_s, next_poll, status, errors,"
            " created_at, updated_at) VALUES (?,?,?,1,?,?,?,'watching',0,?,?)"
            " ON CONFLICT(host, repo, pr) DO UPDATE SET gen=gen+1, interval_s=excluded.interval_s,"
            " cooldown_s=excluded.cooldown_s, next_poll=excluded.next_poll, errors=0, error=NULL,"
            " seen_head=CASE WHEN enabled=1 THEN seen_head END,"
            " seen_base_ref=CASE WHEN enabled=1 THEN seen_base_ref END,"
            " seen_at=CASE WHEN enabled=1 THEN seen_at END,"
            " status=CASE WHEN enabled=1 THEN status ELSE 'watching' END, enabled=1,"
            " updated_at=excluded.updated_at",
            (store.host, store.repo, store.pr, interval, cooldown, now, now, now))


def watches(bus: Bus) -> dict[tuple, dict]:
    return {(r["host"], r["repo"], r["pr"]): dict(r) for r in bus._all("SELECT * FROM pr_watches")}


def loop_running(bus: Bus) -> bool:
    """Whether a watch loop holds the lock now (a loop starting meanwhile retries, see loop)."""
    path = lock_path(bus)
    if not path.exists():
        return False
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


# ------------------------------------------------------------------ one poll


def tick(bus: Bus, now: float | None = None, clock=time.time) -> list[str]:
    """Poll every enabled watch that is due; returns a line per thing done (for the log).
    ``now`` fixes the clock (tests).  Every time is read when it's used: a head is seen when
    GitHub answered, and the next poll is scheduled from when this one ended, so a slow `gh`
    or `git` call never shortens a cooldown, an interval or a backoff."""
    if now is not None:
        clock = lambda: now  # noqa: E731
    out = []
    for w in bus._all("SELECT * FROM pr_watches WHERE enabled=1 AND next_poll<=? ORDER BY next_poll", clock()):
        store = pb.Store(bus, w["host"], w["repo"], w["pr"])
        w = row(bus, store)  # as it is now, not as it was when an earlier watch's poll began
        if not w or not w["enabled"] or w["next_poll"] > clock():
            continue
        try:
            note = poll(bus, store, w, clock)
            if note:
                out.append(f"{store.label}: {note}")
        except Exception as e:  # noqa: BLE001 - one watch's failure never stops the others
            err = getattr(e, "message", None) or str(e) or type(e).__name__
            errors = (w["errors"] or 0) + 1
            wait = min(w["interval_s"] * 2 ** min(errors - 1, 16), max(w["interval_s"], MAX_BACKOFF_S))
            set_fields(bus, store, w["gen"], errors=errors, error=err[:500], next_poll=clock() + wait)
            out.append(f"{store.label}: {err[:200]} (next try in {wait:g}s)")
    return out


def poll(bus: Bus, store: pb.Store, w: dict, clock) -> str | None:
    """Poll one watch: stop it, start or keep its cooldown, update, or draft."""
    gen = w["gen"]
    # Whatever happens below, this watch is next due one interval from now (at the latest: the
    # end of its cooldown), never sooner than the minimum.
    set_fields(bus, store, gen, next_poll=clock() + w["interval_s"])
    review = store.row()
    if review is None or review["finished_at"]:
        stop(bus, store, "its review was finished", gen)
        return "stopped watching: its review was finished"
    info = pb.pr_info(store.host, store.repo, store.pr)  # read-only
    if info.get("state") != "OPEN":
        st = str(info.get("state")).lower()
        stop(bus, store, f"the pull request was {st}", gen)
        return f"stopped watching: the pull request was {st}"
    head, base_ref = info["headRefOid"], info["baseRefName"]
    now = clock()  # when GitHub said so
    fields: dict = {"errors": 0, "error": None}
    note = None
    state = store.load()
    if (head, base_ref) != (w["seen_head"], w["seen_base_ref"]):
        # A new head or base branch: (re)start the cooldown.
        fields.update(seen_head=head, seen_base_ref=base_ref, seen_at=now)
        w.update(seen_head=head, seen_base_ref=base_ref, seen_at=now)
        if behind(state, head, base_ref):
            note = f"new head {head[:12]} on {base_ref}: reviewed once unchanged for {w['cooldown_s']:g}s"
    if behind(state, head, base_ref):
        settled_at = w["seen_at"] + w["cooldown_s"]
        if now < settled_at:
            fields["next_poll"] = max(now + MIN_INTERVAL_S, min(now + w["interval_s"], settled_at))
            fields["status"] = "watching"
        else:
            fields["status"], note = act(bus, store, gen, lambda st: update(bus, store, gen, st, head, base_ref))
    else:
        fields["status"], note = act(bus, store, gen, lambda st: draft(bus, store, gen, st, w, head, base_ref))
    if "next_poll" not in fields:
        fields["next_poll"] = clock() + w["interval_s"]  # from when this poll ended
    set_fields(bus, store, gen, **fields)
    return note


def behind(state: dict, head: str, base_ref: str) -> bool:
    """Whether the review hasn't caught up with this head and base branch yet (an update that
    recorded a new base branch but failed before its request leaves ``update_pending``)."""
    return (head, base_ref) != (state["last_reviewed_head"], state.get("base_ref")) or bool(state.get("update_pending"))


def act(bus: Bus, store: pb.Store, gen: int, step) -> tuple[str, str | None]:
    """Run ``step(state)`` under the PR's lock, which `pr watch`, `pr finish` and a manual
    `pr update`, `draft` and `post` take too, once everything that stops the watcher from acting
    is checked again there: the watch is the one this poll started on (not stopped, turned off
    and on again or given other settings meanwhile), the review isn't finished, no post is
    unfinished, and the thread is neither running a pass, nor failed, nor waiting for the human."""
    with store.lock(notify=False):
        w = row(bus, store)
        review = store.row()
        if not w or not w["enabled"] or w["gen"] != gen or review is None or review["finished_at"]:
            return "stopped", None  # (written nowhere: set_fields drops an older poll's fields)
        # Whatever reaps from here on (active_job, a follow-up's request) reaps this review's
        # thread only (#224): other threads' dead jobs are left to the human's own commands.
        scope, bus.reap_only = bus.reap_only, frozenset({review["thread_id"]})
        try:
            return checked(bus, store, gen, step)
        finally:
            bus.reap_only = scope


def checked(bus: Bus, store: pb.Store, gen: int, step) -> tuple[str, str | None]:
    """act, under the lock: what stops the watcher from acting, then ``step``."""
    state = store.load()
    if state.get("posting"):
        return "waiting: a post didn't finish (rerun it, or `pr update --abandon-unfinished`)", None
    tid = state["thread"]
    if bus.active_job(tid):  # reaps first; the thread is read after it, so a park shows
        return "waiting: a review pass is running", None
    t = bus.thread(tid)
    why = pb.continuable(t)
    if why:
        stop(bus, store, f"its thread {why}", gen)
        return f"stopped: its thread {why}", f"stopped watching: {tid} {why}"
    if t["status"] == "needs_human":
        return f"waiting: {tid} needs you (`agent-bus tail {tid}`)", None
    jobs = [j for j in bus.jobs(tid) if j["kind"] != "debrief"]  # a debrief changes no verdict
    if jobs and jobs[-1]["status"] == "failed":
        return f"waiting: the last pass on {tid} failed (`agent-bus tail {tid}`; then `agent-bus pr update`)", None
    return step(state)


def update(bus: Bus, store: pb.Store, gen: int, state: dict, head: str, base_ref: str) -> tuple[str, str | None]:
    """The cooldown is over: request the follow-up for the head it was waited out on, and only
    that one.  If the PR moved on meanwhile (GitHub or the fetch says another head), whatever it
    is at now waits out a cooldown of its own."""
    # Recorded first, as `pr update` records its own: a failure partway still leaves the attempt audited.
    bus.record_human_action(state["thread"], detail={"pr": store.label, "watch": "update", "head": head,
                                                     "actor": PR_WATCH})
    try:
        out = pb.update_locked(bus, store, expect=(head, base_ref), by=PR_WATCH)
    except pb.Moved as e:
        set_fields(bus, store, gen, seen_head=None, seen_base_ref=None, seen_at=None)
        return "watching", f"{e}: its cooldown starts at the next poll"
    return "watching", out.replace("\n", "; ")


def draft(bus: Bus, store: pb.Store, gen: int, state: dict, w: dict, head: str,
          base_ref: str) -> tuple[str, str | None]:
    """Write the latest pass's draft once every reviewer has a verdict on it (local files only).
    A draft directory that is there already (yours, or a write that didn't finish) is never
    written over, and only the digest of a draft the watcher wrote whole is shown."""
    if behind(state, head, base_ref):
        return "watching", None  # an update changed the state meanwhile (under this lock now)
    history = pb.history_of(bus, state["thread"])
    try:
        rv = pb.read_review(history, state)
    except pb.Fail:
        return "watching", None  # not every verdict is in yet
    key = pb.draft_key(state, rv["passes"])
    if key in (state.get("posted") or []) or (
            state.get("revision", 0) == 0 and rv["head"] in (state.get("posted_heads") or [])):
        return "watching", None  # posted already (by the v1 helper, for an imported review)
    name = f"{state.get('revision', 0)}-{rv['passes']}-{rv['head'][:12]}"  # as make_draft names it
    out = store.drafts / name
    there = (f"watching; a draft of this pass is in {out}: `agent-bus pr show {out}` checks it and prints its "
             "digest")
    if out.exists():
        return ("watching", None) if shown_draft(store, w) == (out, w["digest"]) else (there, None)
    out, built = pb.make_draft(bus, store, state, history=history)
    # Written in full away from the PR's drafts (where `pr post` looks), then moved into place in
    # one step: an interrupted write leaves no directory, so the next poll drafts it again.
    stage = store.drafts.parent / ".staging" / f"{store.key}__{out.name}"
    shutil.rmtree(stage, ignore_errors=True)
    try:
        dig = pb.write_draft(stage, built)
    except pb.Fail:
        dig = None  # over GitHub's limit: draft.json is kept for the human to shorten, as `pr draft` does
    out.parent.mkdir(parents=True, exist_ok=True)
    stage.rename(out)
    if dig is None:
        return there, None
    set_fields(bus, store, gen, drafted=out.name, digest=dig)  # only once it's in place, whole
    return "watching", f"draft {out.name} ready (digest {dig}): read it, then post it yourself"


def shown_draft(store: pb.Store, w: dict) -> tuple[Path, str] | None:
    """The draft the watcher wrote, while it is still as written: its draft.json still has the
    digest recorded, with its preview next to it (`pr draft` or an edit since then hides it)."""
    if not w.get("drafted") or not w.get("digest"):
        return None
    out = store.drafts / w["drafted"]
    try:
        same = pb.digest(json.loads((out / "draft.json").read_text())) == w["digest"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (out, w["digest"]) if same and (out / "draft.md").exists() else None


def pending_draft(bus: Bus, store: pb.Store, w: dict, review: dict) -> tuple[Path, str] | None:
    """The watcher's draft, while the human still has it to read and post (#224): as the watcher
    wrote it (see shown_draft; checked on the very payload judged below), for the review
    (``review``, its row) as it is now (its thread, revision, base and head, and the thread's
    latest pass at that head, a thread neither cancelled nor finished), with no update pending,
    and not posted yet."""
    if not w["enabled"] or not w.get("drafted") or not w.get("digest") or review["finished_at"]:
        return None
    out = store.drafts / w["drafted"]
    state = json.loads(review["state"])
    try:
        d = json.loads((out / "draft.json").read_text())
        same = pb.digest(d) == w["digest"] and (out / "draft.md").exists()
        t = bus.thread(state["thread"])
    except (OSError, ValueError, KeyError, TypeError, BusError):
        return None
    if (not same or not isinstance(d, dict) or pb.continuable(t)
            or (d.get("thread"), d.get("revision"), d.get("base"), d.get("head"))
            != (state["thread"], state.get("revision", 0), state["base"], state["last_reviewed_head"])
            or (d.get("pass"), d.get("head")) != (t["round"], (t["refs"] or {}).get("head_commit_id"))
            or state.get("update_pending") or d.get("key") in (state.get("posted") or [])
            or (state.get("revision", 0) == 0 and d.get("head") in (state.get("posted_heads") or []))):
        return None
    return out, w["digest"]


def attention(bus: Bus, threads: set[str] | None = None) -> dict[str, dict]:
    """What a watched review needs from the human, by its thread id (`agent-bus threads`,
    `agent-bus stream`): a post that didn't finish, else the watcher's draft to read and post.
    ``threads``: only those."""
    with bus.snapshot():  # the watch, review and thread as they were at one moment
        return _attention(bus, threads)


def _attention(bus: Bus, threads: set[str] | None) -> dict[str, dict]:
    out = {}
    for r in bus._all("SELECT r.* FROM pr_reviews r JOIN pr_watches w USING (host, repo, pr)"
                      " WHERE w.enabled=1 AND r.finished_at IS NULL"):
        if threads is not None and r["thread_id"] not in threads:
            continue
        store = pb.Store(bus, r["host"], r["repo"], r["pr"])
        state = json.loads(r["state"])
        if state.get("posting"):
            out[r["thread_id"]] = {"pr": store.url, "note": (
                f"a post of the review of {store.label} didn't finish: rerun that `agent-bus pr post`, or "
                f"`agent-bus pr update {store.url} --abandon-unfinished`")}
            continue
        w = row(bus, store)
        found = pending_draft(bus, store, w, dict(r)) if w else None
        if found:
            out[r["thread_id"]] = {"pr": store.url, "dir": str(found[0]), "digest": found[1], "note": (
                f"the push watcher drafted a review of {store.label}: read {found[0] / 'draft.md'}, then "
                f"`agent-bus pr post {store.url} --approved {found[1]}` if it should go out")}
    return out


# ------------------------------------------------------------------ the loop


def lock_path(bus: Bus) -> Path:
    return Path(f"{bus.path}.pr-watch.lock")


def spawn_loop(bus: Bus) -> None:
    """Start a detached `agent-bus pr watch-loop` (one runs at a time: a second exits soon).  It
    runs elsewhere, so it gets this database and config by absolute path."""
    logs = cfg.state_dir() / "logs"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = dict(os.environ, AGENT_BUS_DB=os.path.abspath(bus.path))
    for var in ("AGENT_BUS_ALLOW_HUMAN", "AGENT_BUS_PEER"):  # it acts as PR_WATCH, never as the human
        env.pop(var, None)
    if os.environ.get("AGENT_BUS_CONFIG"):
        env["AGENT_BUS_CONFIG"] = os.path.abspath(os.environ["AGENT_BUS_CONFIG"])
    with open(logs / "pr-watch.log", "ab") as log:
        procinfo.reap_later(subprocess.Popen(
            [*cfg.self_command(), "pr", "watch-loop"], stdin=subprocess.DEVNULL, stdout=log, env=env,
            stderr=subprocess.STDOUT, start_new_session=True, cwd=str(cfg.state_dir())))


def enabled(bus: Bus) -> bool:
    return bus._one("SELECT 1 FROM pr_watches WHERE enabled=1 LIMIT 1") is not None


def ensure_loop_quietly(bus: Bus) -> bool:
    """Start the loop again if a watch is on and none runs (after a reboot, say), from one of
    the human's own commands (cli.main, #224): only from their terminal, as prbridge.actor
    judges it, so an agent's shell never starts it.  It acts as PR_WATCH whoever starts it; a
    second one exits (see loop).  Never fails the caller; returns whether it started one."""
    try:
        if not enabled(bus) or loop_running(bus):
            return False
        from . import provenance
        if not pb.human_terminal(bus.human_provenance or provenance.collect("pr watch-loop (restart)")):
            return False
        spawn_loop(bus)
        return True
    except Exception:  # noqa: BLE001
        return False


def take(lock, tries: int = 10) -> bool:
    """The loop's lock, retried briefly: `pr list` probes it for a moment, and must not make a
    starting loop think another one runs."""
    for i in range(tries):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if i + 1 < tries:
                time.sleep(0.2)
    return False


def loop(bus: Bus, until: float | None = None, log=print) -> int:
    """Poll the watches as they fall due until none is left (or ``until``, for tests).  One loop
    per database (a lock file next to it): another one started meanwhile exits."""
    from . import worker
    with open(lock_path(bus), "a") as lock:
        while True:
            if not take(lock):
                return 0  # another loop has it
            while until is None or time.time() < until:
                for line in tick(bus):
                    log(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}", flush=True)
                try:
                    # A watched review's follow-up whose worker never started is relaunched (a
                    # bounded number of times), as every agent-bus command does, or its verdict
                    # never comes.  Other threads' jobs are left to those commands.
                    watched = frozenset(r["thread_id"] for r in bus._all(
                        "SELECT r.thread_id FROM pr_reviews r JOIN pr_watches w USING (host, repo, pr)"
                        " WHERE w.enabled=1"))
                    worker.relaunch_stalled(bus, only=watched)
                except Exception:  # noqa: BLE001
                    pass
                due = bus._one("SELECT MIN(next_poll) AS due FROM pr_watches WHERE enabled=1")["due"]
                if due is None:
                    break
                nap = min(max(due - time.time(), 1), RESCAN_S)
                time.sleep(nap if until is None else min(nap, max(until - time.time(), 0)))
            fcntl.flock(lock, fcntl.LOCK_UN)
            # A watch turned on just as this loop found none left may have had its own loop
            # turned away by the lock: look once more after letting go.
            if (until is not None and time.time() >= until) or not enabled(bus):
                return 0
