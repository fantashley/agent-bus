"""The ``agent-bus`` command: the human's CLI, plus the MCP server, worker and hooks
entry points that client configs start (left out of the top-level help, #84)."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import textwrap
import time

from . import config as cfg
from . import evidence as ev
from . import hooks, provenance, rex
from .db import (HUMAN, PR_AGENT, SYSTEM, Bus, BusError, format_progress, head_build_attempt, is_quiet, majority,
                 review_progress, wrap_peer)
from .service import Service, finished_line, present, thread_summary, thread_times
from .worker import format_review

COLORS = {"claude": "\x1b[38;5;173m", "codex": "\x1b[38;5;75m", "antigravity": "\x1b[38;5;114m",
          "copilot": "\x1b[38;5;141m",
          HUMAN: "\x1b[1;38;5;220m", SYSTEM: "\x1b[2m"}
RESET = "\x1b[0m"


def _color(who: str, text: str, enabled: bool) -> str:
    return f"{COLORS.get(who, '')}{text}{RESET}" if enabled else text


def format_message(m: dict, color: bool) -> str:
    when = time.strftime("%H:%M:%S", time.localtime(m["created_at"]))
    who = "human" if m["sender"] == HUMAN else ("bus" if m["sender"] == SYSTEM else m["sender"])
    tag = m["kind"]
    if m["data"].get("proposal_id"):
        tag += " " + m["data"]["proposal_id"]
    if m["kind"] == "vote":
        tag += f" {m['data'].get('stance')} {m['data'].get('on')}"
    if m["kind"] == "review_verdict":
        tag += " " + str(m["data"].get("verdict"))
    to = f" → {m['recipient']}" if m["recipient"] else ""
    head = _color(m["sender"], f"[{when}] #{m['id']} {who}{to} ({tag}, r{m['round'] or '-'})", color)
    body = textwrap.indent(m["body"].rstrip(), "    ")
    if m["sender"] != HUMAN or "provenance" not in m:
        return f"{head}\n{body}"
    warn, info = provenance_lines(m["provenance"], m.get("provenance_records", 1), color)
    return "\n".join([head, *warn, body, *info])


WARN = "\x1b[1;31m"


def provenance_lines(rec: dict | None, records: int, color: bool) -> tuple[list[str], list[str]]:
    """A human action's provenance (#108): flags first and loud, then where it came from."""
    warn, info = provenance.describe(rec, records)
    w = [f"    !! {d}" for d in warn]
    return ([f"{WARN}{x}{RESET}" for x in w] if color else w), [_color(SYSTEM, f"    {x}", color) for x in info]


def format_action(a: dict, color: bool) -> str:
    """A recorded human action that posted no message (#108), e.g. a resume or a cancel."""
    when = time.strftime("%H:%M:%S", time.localtime(a["created_at"]))
    detail = ", ".join(f"{k} {v}" for k, v in a["detail"].items()
                       if k in ("rounds", "peers", "job", "agent", "pr", "step", "digest", "watch", "head")
                       and v not in (None, [], ""))
    # An `agent-bus pr` action run from anywhere but the human's own terminal (#151) says so.
    who = a["detail"].get("actor") if a["detail"].get("actor") not in (None, HUMAN) else "human"
    head = _color(HUMAN, provenance.printable(f"[{when}] {who} action: {a['command']}"
                                              + (f" ({detail})" if detail else "")), color)
    warn, info = provenance_lines(a["provenance"], 1, color)
    return "\n".join([head, *warn, *info])


def _merged(msgs: list[dict], actions: list[dict]) -> list[tuple[str, dict]]:
    """Messages and message-less human actions in the order they happened."""
    items = [("m", m) for m in msgs] + [("a", a) for a in actions]
    return sorted(items, key=lambda it: (it[1]["created_at"], it[0] == "m"))


def format_evidence(t: dict, color: bool) -> str | None:
    """A thread's evidence (#114) for `history` and `tail`: every item, in full, or None."""
    items = ev.of(t)
    if not items:
        return None
    who = "human" if t["initiator"] == HUMAN else t["initiator"]
    lines = [_color(t["initiator"], f"evidence from {who} ({len(items)} item{'s' if len(items) != 1 else ''}, "
                                    "shown to every peer):", color)]
    for i, it in enumerate(items, 1):
        at = f" (added at head {str(it['head'])[:12]})" if it.get("head") else ""  # by a later request (#265)
        lines.append(_color(t["initiator"], provenance.printable(f"  [{i}] {it['title']}{at}"), color))
        # Terminal controls in pasted output (a captured log's escape sequences) are shown as "?".
        body = "\n".join(provenance.printable(line.replace("\t", "    ").rstrip())
                         for line in it["text"].strip("\r\n").splitlines())
        lines.append(textwrap.indent(body, "    "))
    return "\n".join(lines)


def read_evidence(specs: list[str]) -> list[dict] | None:
    """`ask --evidence TITLE=PATH` items, read here by the human's own CLI (`-` is stdin)."""
    if len(specs) > ev.MAX_ITEMS:
        raise ValueError(f"{len(specs)} --evidence items; at most {ev.MAX_ITEMS} are allowed")
    items = []
    left = ev.MAX_TOTAL  # what the combined cap still allows, titles included
    for spec in specs:
        title, sep, path = spec.partition("=")
        if not sep or not title.strip() or not path:
            raise ValueError(f"--evidence expects TITLE=PATH (or TITLE=- for stdin), got {spec!r}")
        left -= len(" ".join(title.split()))
        cap = min(ev.MAX_TEXT, left)
        if cap < 1:
            raise ValueError(f"--evidence {title!r}: the items before it use up the {ev.MAX_TOTAL}-character "
                             "total; nothing was created")
        # Never more than what the caps still allow plus one character, so an oversized file
        # or an endless stream is refused without being read whole; line endings are kept.
        try:
            if path == "-":
                text = sys.stdin.read(cap + 1)
            else:
                with open(os.path.expanduser(path), encoding="utf-8", errors="replace", newline="") as f:
                    text = f.read(cap + 1)
        except OSError as e:
            raise ValueError(f"--evidence {title!r}: can't read {path}: {e.strerror or e}") from None
        if len(text) > cap:
            which = (f"over {ev.MAX_TEXT} characters" if cap == ev.MAX_TEXT
                     else f"over the {ev.MAX_TOTAL}-character total with the items before it")
            raise ValueError(f"--evidence {title!r} is {which}; nothing was created: "
                             "trim it to the relevant part (agent-bus never cuts evidence short)")
        left -= len(text)
        items.append({"title": title, "text": text})
    return items or None


def thread_header(t: dict) -> str:
    """The first line of `agent-bus tail`: the thread, its kind and who is on it in which role
    (#101), so a thread with a single peer doesn't read as that peer alone."""
    init = "the human user" if t["initiator"] == HUMAN else t["initiator"]
    others = [p for p in t["participants"] if p != t["initiator"]]
    if t["kind"] == "review":
        reviewers = (t["refs"] or {}).get("reviewers") or others
        roles = f"requested by {init} · reviewer{'s' if len(reviewers) != 1 else ''}: {', '.join(reviewers)}"
    elif t["kind"] == "discussion":
        roles = f"started by {init} · peer{'s' if len(others) != 1 else ''}: {', '.join(others) or '-'}"
    else:
        roles = f"started by {init} · with {', '.join(others) or '-'}"
    return f"agent-bus {t['id']} · {t['kind']} · {roles}"


def thread_status(bus: Bus, thread: str, builds: dict[str, list[dict]] | None = None) -> tuple[str, str | None, str]:
    """Map bus state to (OSC 7501 state, blocked kind, message).  ``builds``: the thread's
    head_build events by job id, as `tail` has read them so far: while the active job's
    worker builds the head (#206), the line says so rather than that its reviewer reviews."""
    t = bus.thread(thread)
    job = bus.active_job(thread)
    if t["status"] == "resolved":
        if (t["refs"] or {}).get("finished"):  # #145
            return "done", None, f"{thread}: resolved, {finished_line(t['refs']['finished'])}"
        return "done", None, f"{thread}: resolved" + (f" on {t['final_proposal']}" if t["final_proposal"] else "")
    if t["status"] == "needs_human":
        return "blocked", "question", f"{thread}: needs human"
    if t["status"] == "cancelled":
        return "idle", None, f"{thread}: cancelled"
    if not job and t["kind"] == "review":
        st = bus.review_standings(thread)
        if st["changes_requested"]:
            return "idle", None, f"{thread}: changes requested by {', '.join(st['changes_requested'])}"
    if job:
        if t["kind"] == "review":
            build = head_build_attempt((builds or {}).get(job["id"], []), job.get("lease_owner"))
            if build and build["end"] is None and build["owner"] in (None, job.get("lease_owner")):
                return "working", None, f"{thread}: building head {build['head'][:12]} with nix (pass {t['round']})"
            return "working", None, f"{thread}: {(t['refs'] or {}).get('reviewer')} reviewing (pass {t['round']})"
        return "working", None, f"{thread}: round {t['round']}/{t['max_rounds']}"
    # Waiting on an interactive session that has mail here: only the human can nudge it (#20).
    waiting = hooks.mail_waiting(bus, thread)
    if waiting:
        return "blocked", "question", "; ".join(f"{w['agent']} has mail on {thread}" for w in waiting)
    return "idle", None, f"{thread}: waiting"


def peer_status(bus: Bus, thread: str, peer: str) -> tuple[str, str | None, str]:
    t = bus.thread(thread)
    if t["status"] == "cancelled":
        return "idle", None, f"{peer}: cancelled"
    if t["status"] == "needs_human":
        return "blocked", "question", f"{peer}: needs human"
    if bus.peer_busy(thread, peer) and bus.active_job(thread):
        return "working", None, f"{peer}: thinking (round {t['round']})"
    st = bus.standings(thread).get(peer)
    if t["status"] == "resolved":
        if t["kind"] == "review":
            return "done", None, f"{peer}: review posted"
        if (t["refs"] or {}).get("finished"):  # closed without consensus (#409)
            return "done", None, f"{peer}: finished without consensus"
        return "done", None, f"{peer}: agreed on {t['final_proposal']}"
    if t["kind"] == "review":
        # An open review: only a verdict on the current head counts (#143); an older one is stale.
        mine = bus.review_standings(thread)["reviewers"].get(peer) or {}
        if mine.get("state") in ("approved", "changes_requested"):
            return "idle", None, f"{peer}: {mine['state'].replace('_', ' ')}"
    if st:
        return "idle", None, f"{peer}: {st['stance']} {st['proposal_id']}"
    return "idle", None, f"{peer}: waiting"


def _escaped(text: str) -> str:
    """Event text as one printable line (#161): line breaks and other control characters
    (a tool's error output, terminal escapes) escaped, so each event stays one line."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", lambda m: m.group().encode("unicode_escape").decode(), text)


# The event kinds that carry a peer's own streamed words, which `tail --events-only` leaves out
# (a progress note, #289, is a line of its text).
PEER_OUTPUT = ("text", "thinking", "progress_note")


def cmd_tail(bus: Bus, args: argparse.Namespace) -> int:
    color = rex.stdout_is_tty() and not args.no_color
    # OSC 7501 status is a Rex feature: only emit it inside Rex.
    status = (not args.no_status) and rex.stdout_is_tty() and bool(os.environ.get("REX_BLOCK"))
    notify = args.notify and rex.stdout_is_tty()
    notices = hooks.MailNotices()
    last_msg = last_ev = last_act = 0
    last_status = None
    builds: dict[str, list[dict]] = {}  # the head_build events read so far, by job (#206)
    t = bus.thread(args.thread)
    # --events-only (#122): event lines alone, so grepping for denials or timeouts doesn't
    # match the text of a review or proposal: no messages, and none of the peers' own
    # streamed text or thinking either (a verdict also streams as a text event).
    only = getattr(args, "events_only", False)
    if not only:
        print(_color(SYSTEM, thread_header(t), color))
        print(_color(SYSTEM, f"goal: {t['goal']}", color))
        shared = format_evidence(t, color)
        if shared:
            print(shared)
    if args.peer and not only:
        print(_color(SYSTEM, f"viewing {args.peer} (output only; intervene with `agent-bus reply`)", color))
    from . import worker
    try:
        while True:
            bus.expire_discussion(args.thread)  # parked once its deadline passes (#74)
            worker.relaunch_stalled(bus)  # its job's worker may never have started (#64)
            msgs = bus.history(args.thread, after_id=last_msg)["messages"]
            acts = bus.human_actions(args.thread, after_id=last_act)
            last_msg = msgs[-1]["id"] if msgs else last_msg
            last_act = acts[-1]["id"] if acts else last_act
            for k, m in ([] if only else _merged(msgs, acts)):
                if k == "a":
                    print(format_action(m, color), flush=True)
                elif not args.peer or m["sender"] in (args.peer, HUMAN, SYSTEM):
                    print(format_message(m, color), flush=True)
            every = args.peer or args.events or only
            # Every kind, so a new one is never hidden (#179); --events-only drops only the
            # peers' own words.  Without --events, only the head's nix build (#188), which runs
            # before any peer's turn: the only kind read, up to the thread's latest event, so
            # the next poll starts after it (#198).
            upto = None if every else bus.last_event_id(args.thread)
            for e in bus.events(args.thread, after_id=last_ev, agent=args.peer,
                                kind=None if every else "head_build", upto_id=upto):
                last_ev = e["id"]
                if e["kind"] == "head_build" and e["job_id"]:
                    builds.setdefault(e["job_id"], []).append(e)
                if not (only and e["kind"] in PEER_OUTPUT):
                    who = e["agent"] or "worker"
                    print(_color(SYSTEM, f"  · {who} {e['kind']}: {_escaped(e['text'] or '')}", color), flush=True)
            last_ev = max(last_ev, upto or 0)
            st = peer_status(bus, args.thread, args.peer) if args.peer else thread_status(bus, args.thread, builds)
            if notify and not args.peer:
                for w in notices.new(hooks.mail_waiting(bus, args.thread)):
                    sys.stdout.write(rex.notify("agent-bus", hooks.describe_mail(w)))
                    sys.stdout.flush()
            if status and st != last_status:
                ident = f"bus.{args.peer}" if args.peer else None
                sys.stdout.write(rex.osc7501(st[0], msg=st[2], kind=st[1], id=ident))
                sys.stdout.flush()
                last_status = st
            if args.once:
                return 0
            time.sleep(1.0)
    except KeyboardInterrupt:
        return 0


def cmd_stream(bus: Bus, args: argparse.Namespace) -> int:
    """One line per notable event: verdicts, finals, status changes, failed jobs, the
    push watcher's drafts (#224), and with `progress` in --kinds, a reviewer's progress notes
    (#289), and with `needs_human` in --kinds, each discussion parked for the human (#409).

    Built for notification hooks (each stdout line is one event).  Starts from now
    unless --from-start; with --threads it exits once all of them are closed, failed or
    waiting for the author's fix to a review.
    """
    kinds = set(args.kinds.split(","))
    wanted = set(args.threads or [])
    row = bus._one("SELECT COALESCE(MAX(id), 0) AS m FROM messages")
    last_msg = 0 if args.from_start else row["m"]
    # A reviewer's progress notes (#289): opt in, since a long pass writes many.
    progress = "progress" in kinds
    last_note = 0 if args.from_start or not progress else bus._one(
        "SELECT COALESCE(MAX(id), 0) AS m FROM events")["m"]
    status: dict[str, str] = {}
    # Failures that predate this stream are history; anything that fails after it starts,
    # including a dead worker this stream's own reap() discovers, is reported.
    preexisting = {r["id"] for r in bus._all("SELECT id FROM jobs WHERE status='failed'")}
    reported: set[str] = set()
    first = True
    mail = "mail" in kinds
    notices = hooks.MailNotices()
    one_line = lambda text, n: " ".join(str(text).split())[:n]  # noqa: E731
    from . import prwatch
    watching = "pr_draft" in kinds and bus._has_table("pr_watches")

    def ready_drafts() -> dict[tuple[str, str], dict]:
        """The push watcher's drafts waiting for the human (#224), by (thread, digest)."""
        return {(tid, a["digest"]): a for tid, a in prwatch.attention(bus, wanted or None).items() if "digest" in a}

    # Like failures: drafts already waiting when the stream starts are history (unless --from-start).
    told = set() if args.from_start or not watching else set(ready_drafts())

    def drafts() -> None:
        for (tid, dig), a in ready_drafts().items() if watching else ():
            if (tid, dig) not in told:
                told.add((tid, dig))
                print(_escaped(f"PR_DRAFT {tid} {a['pr']}: {a['dir']}/draft.md ready to read (digest {dig})"),
                      flush=True)

    # Discussions parked for the human (#409): opt in.  The backlog on the first poll, then
    # each new park once.  A park is keyed on the deadline the discussion had: only a resume
    # (`agent-bus resume`, or an automatic one) reopens a parked discussion, and it always sets
    # a new deadline, so a park after a resume alerts again, however quickly it came.
    parks = "needs_human" in kinds
    announced: set[tuple[str, float | None]] = set()

    def parked() -> None:
        # One query, so a park and its planned automatic resume (written in one transaction)
        # are read from the same snapshot: one that resumes by itself is left out.
        for r in bus._all("SELECT id, deadline FROM threads t WHERE kind='discussion' AND status='needs_human'"
                          " AND NOT EXISTS (SELECT 1 FROM auto_resumes a WHERE a.thread_id=t.id)"
                          " ORDER BY updated_at, id"):
            if (wanted and r["id"] not in wanted) or (r["id"], r["deadline"]) in announced:
                continue
            announced.add((r["id"], r["deadline"]))
            # Fixed text, the thread id alone: no peer's words or goal reach a notification.
            print(f"NEEDS_HUMAN {r['id']} — see agent-bus threads", flush=True)

    def drain() -> None:
        nonlocal last_msg
        for r in bus._all("SELECT id FROM messages WHERE id>? ORDER BY id", last_msg):
            m = bus.message(r["id"])
            last_msg = m["id"]
            if (wanted and m["thread_id"] not in wanted) or m["kind"] not in kinds:
                continue
            who = "human" if m["sender"] == HUMAN else m["sender"]
            extra = m["data"].get("verdict") or m["data"].get("proposal_id") or ""
            print(one_line(f"{m['kind'].upper()} {m['thread_id']} {who} {extra}: {m['body']}", 300), flush=True)

    def notes() -> None:
        nonlocal last_note
        for e in bus._all("SELECT * FROM events WHERE id>? AND kind='progress_note' ORDER BY id", last_note):
            last_note = e["id"]
            if (wanted and e["thread_id"] not in wanted) or not e["agent"]:
                continue
            # The note is peer text: fenced, on one line.
            line = f"PROGRESS {e['thread_id']} {e['agent']}: {wrap_peer(e['agent'], e['text'] or '')}"
            print(_escaped(one_line(line, 500)), flush=True)

    def failures() -> None:
        for tid in (wanted or [t["id"] for t in bus.threads(include_closed=True, limit=200)]):
            for j in bus.jobs(tid):
                if j["status"] == "failed" and j["id"] not in preexisting and j["id"] not in reported:
                    reported.add(j["id"])
                    print(one_line(f"JOB_FAILED {tid} {j['id']}: {j['error'] or ''}", 300), flush=True)

    def settled(tid: str) -> bool:
        """Closed, or open with no worker left and nothing more to come: its last job failed,
        or it is a review waiting for the author's fix (#143)."""
        if bus.active_job(tid):
            return False
        try:
            t = bus.thread(tid)
        except BusError:
            return False  # not (yet) a thread
        if t["status"] in ("resolved", "needs_human", "cancelled"):
            return True
        js = bus.jobs(tid)
        if bool(js) and js[-1]["status"] == "failed":
            return True
        return t["kind"] == "review" and bool(bus.review_standings(tid)["changes_requested"])

    try:
        from . import autoresume
        while True:
            # The lazy sweep runs here, after the snapshots above, not before this command:
            # a job it fails (out of launch attempts, #64) is reported like any other.
            autoresume.sweep_quietly(bus)
            bus.reap()
            # Judged before this poll's reports, so whatever settled them (a verdict, its mail,
            # a status change) is reported below before the stream exits.
            done = bool(wanted) and all(settled(t) for t in wanted)
            drain()
            if progress:
                notes()
            for t in bus.threads(include_closed=True, limit=200):
                if wanted and t["id"] not in wanted:
                    continue
                if status.get(t["id"]) != t["status"] and not first and t["status"] != "open":
                    print(one_line(f"THREAD {t['id']} {t['status']}: {t['goal']}", 200), flush=True)
                status[t["id"]] = t["status"]
            if mail:
                # Only watched threads count, before a notice is recorded.
                for w in notices.new(hooks.mail_waiting(bus, wanted or None)):
                    print(one_line(f"MAIL {hooks.describe_mail(w)}", 300), flush=True)
            failures()
            drafts()
            if parks:
                parked()
            first = False
            if done:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def cmd_ask(bus: Bus, args: argparse.Namespace) -> int:
    svc = Service(bus, HUMAN)
    peers = ([p.strip() for p in args.with_.split(",")] if args.with_.strip() else []) if args.with_ is not None else None
    settings: dict = {}
    for item in args.settings:
        key, sep, value = item.partition("=")
        agent, dot, field_ = key.rpartition(".")  # the last dot: a host alias may have dots (#18)
        if not sep or not dot or field_ not in ("model", "effort"):
            raise ValueError(f"--set expects AGENT.model=VALUE or AGENT.effort=VALUE, got {item!r}")
        settings.setdefault(agent, {})[field_] = value
    res = svc.start_discussion(args.prompt, peers=peers, repo=args.repo, max_rounds=args.rounds,
                               deadline_minutes=args.deadline, watch=args.watch, peer_settings=settings or None,
                               evidence=read_evidence(args.evidence))
    tid = res["thread"]["id"]
    print(f"started {tid} with {', '.join(res['thread']['participants'])} (job {res['job']['id']})")
    from . import quota
    for agent, b in (res.get("skipped_peers") or {}).items():
        print(f"left out {agent}: {quota.describe(agent, {**b, 'scope': b['scope'] or ''})}")
    if res.get("watch"):
        print(f"rex viewers: {json.dumps(res['watch'])}")
    print(f"follow with: agent-bus tail {tid}")
    if args.wait:
        from . import worker
        while bus.thread(tid)["status"] == "open" and bus.active_job(tid):
            time.sleep(2)
            worker.relaunch_stalled(bus)  # its worker may never have started (#64)
        _print_history(bus, tid, color=rex.stdout_is_tty())
    return 0


def cmd_remote_agents(conf: cfg.Config, args: argparse.Namespace) -> int:
    """`agents --remote` / `--host ALIAS` (#18): what each configured host says it has.  The only
    form of `agents` that opens a connection."""
    from . import remote
    for alias in args.host:
        conf.host(alias)  # an unconfigured host fails before any is asked
    aliases = args.host or list(conf.host_map())
    if not aliases:
        raise ValueError("no hosts are configured: add one under `hosts` in config.json (see the README, "
                         "\"Agents on other machines\")")
    out: dict[str, dict] = {}
    for alias in aliases:
        try:
            out[alias] = {"reachable": True, **remote.probe(conf, alias)}
        except remote.RemoteError as e:
            out[alias] = {"reachable": False, "error": e.code, "message": e.message}
    if args.json:
        print(json.dumps(out, indent=2))
        return 0 if all(h["reachable"] for h in out.values()) else 1
    for alias, h in out.items():
        host = conf.host(alias)
        where = host.target if host.transport == "ssh" else "a local command"
        if not h["reachable"]:
            print(f"{alias} ({where}): {h['error']}: {h['message']}")
            continue
        # Reviews need a host whose agent-bus has them (#18 stage 2): said here, so an older one
        # is found before a review is refused with REMOTE_VERSION_MISMATCH.
        reviews = ("discussions and reviews" if remote.REVIEW_READS in h["capabilities"] else
                   "discussions and reviews, but none with read_repos or upstream_sources: update its agent-bus for "
                   "those" if remote.REVIEW in h["capabilities"] else
                   "discussions only: its agent-bus is from before remote reviews, update it to review there")
        print(f"{alias} ({where}): agent-bus {h['agent_bus']} on {h['platform']} ({reviews})")
        for name, a in h["agents"].items():
            takes = a["available"] and a["gate"] is not None and a["gate"]["ok"] and not a["out_of_usage"]
            known = conf.is_peer(f"{name}@{alias}")
            print(f"  {'yes' if takes else 'no ':<4} {name + '@' + alias:<24} "
                  + (a["reason"] if not a["available"] else (a["version"] or "version unknown"))
                  + (f" [harness {a['harness']}]" if a["harness"] != name else ""))
            if a["available"] and not known:
                print(f"       to name it here, add hosts.{alias}.participants.{name} = \"{a['harness']}\"")
            if a["available"] and (a["gate"] is None or not a["gate"]["ok"]):
                print(f"       can't take turns: {((a['gate'] or {}).get('error') or 'its launch gate gave no answer')}")
            if a["out_of_usage"]:
                left = a["out_of_usage"]["resets_in_s"]
                print("       out of usage" + (f" for about {round(left / 60)} more minute(s)" if left is not None else ""))
    return 0 if all(h["reachable"] for h in out.values()) else 1


def _instructions() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        raise ValueError("give the instructions on stdin, e.g. `agent-bus change start . HEAD --participant codex "
                         "< instructions.md`")
    return sys.stdin.read()


def _age(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", text or "")
    if not m:
        raise ValueError(f"--older-than takes an age such as 30d, 12h, 90m or a number of seconds (got {text!r})")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_change(bus: Bus, args: argparse.Namespace) -> int:
    """`agent-bus change` (#17 stage 2, PR 3; docs/design/writable-participants.md)."""
    from . import changes, worker
    if args.change_cmd == "list":
        rows = changes.listing(bus)
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0
        for r in rows:
            print(f"{r['thread']}  {r['status']}  {r['participant']}  {r['repo']}  base {str(r['base'])[:12]}")
            for p in r["proposals"]:
                flags = [f for f, on in (("partial", p["partial"]), ("pruned", p["pruned"])) if on]
                print(f"  {p['n']}: {p['ref']} {p['commit'] or '-'} {p['state']}"
                      + (f" ({', '.join(flags)})" if flags else ""))
            if r["workspace"]:
                print(f"  workspace: {r['workspace']}")
        if not rows:
            print("no change threads")
        return 0
    if args.change_cmd == "prune":
        out = changes.prune(bus, _age(args.older_than))
        for ref in out["deleted_refs"]:
            print(f"deleted {ref}")
        for ref in out["kept_refs"]:
            print(f"kept {ref}: an open review uses it")
        for why in out["skipped_refs"]:
            print(f"skipped {why}")
        for tid in out["removed_workspaces"]:
            print(f"removed {tid}'s workspace")
        if not any(out.values()):
            print("nothing to prune")
        return 0
    if args.change_cmd == "import":
        out = changes.import_change(bus, args.thread, args.n)
        print(f"{'created' if out['created'] else 'already there:'} branch {out['branch']} at {out['commit']} "
              f"(change {out['n']} of {args.thread})")
        return 0
    conf = cfg.Config.load()
    timeout = None if args.timeout is None else args.timeout * 60
    if args.change_cmd == "start":
        from .service import Service
        if not os.path.isdir(os.path.expanduser(args.repo)):
            raise ValueError(f"{args.repo} is not a directory")
        repo = cfg.repo_root(os.path.expanduser(args.repo))
        if args.base == "HEAD":
            base = _head_commit(repo)
        elif re.fullmatch(r"[0-9a-fA-F]{7,40}", args.base):
            base, _, _ = Service._resolve_review_ids(repo, args.base, args.base, None)
        else:
            raise ValueError(f"the base must be a commit id (or an unambiguous prefix of at least 7 hex digits) or "
                             f"HEAD, got {args.base!r}")
        t, job = changes.start(bus, conf, repo, base, args.participant, _instructions(), timeout)
        worker.launch(bus, job["id"])
        print(f"started {t['id']}: {args.participant} writes a change on {base} (job {job['id']})")
        print(f"follow with: agent-bus tail {t['id']}")
        return 0
    job = changes.revise(bus, conf, args.thread, _instructions(), timeout)
    worker.launch(bus, job["id"])
    print(f"asked for a revision of {args.thread} (job {job['id']})")
    print(f"follow with: agent-bus tail {args.thread}")
    return 0


def _head_commit(repo: str) -> str:
    """The checked-out commit, git's HEAD (in a colocated jj repo, jj's @-)."""
    from . import writable
    out = subprocess.run([writable.trusted_git(), "-C", repo, "--no-replace-objects", "rev-parse", "--verify",
                          "HEAD^{commit}"], capture_output=True, text=True, timeout=60)
    head = out.stdout.strip()
    if out.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError(f"can't tell {repo}'s checked-out commit; give the base's commit id")
    return head


def _when(ts: float) -> str:
    """A compact local time for the threads table: ``12-16 14:05``."""
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def _home(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if home != "/" and (path == home or path.startswith(home + "/")) else path


def review_line(t: dict) -> str | None:
    """A review's follow-ups for the threads table, in words, or None before the first one
    (and with no budget warning): ``2 follow-ups, 1 with new blocking findings (budget 3)``."""
    p = review_progress(t)
    n = p["follow_ups"]
    if not n and not p["budget_warning"] and not p["waiting_for_human"]:
        return None
    out = f"{n} follow-up{'' if n == 1 else 's'}"
    if p["new_blocker_follow_ups"] is None:  # started before #140: every follow-up counts
        out += f" (budget {p['followup_budget']})"
    else:
        out += f", {p['new_blocker_follow_ups']} with new blocking findings (budget {p['followup_budget']})"
    if p["waiting_for_human"]:
        return out + "; over its limit, waiting for you"
    return out + ("; budget warning: reviewers now defer nice-to-haves" if p["budget_warning"] else "")


def needs_you(bus: Bus, ts: list[dict]) -> dict[str, str]:
    """Why each of ``ts`` waits for the human, and what they can do, by thread id (#84).

    A thread parked as needs_human says why from its state where that is recorded (a
    planned automatic resume, the review's follow-up budget), otherwise from the bus's
    latest notice on it, leaving out routine ones and a later debrief's.  An open thread
    with nothing running needs the human when its last job failed, or when an idle
    interactive session has mail there: only a nudge wakes it (#20).  A pull request review's
    thread with the push watch on needs them for the watcher's draft, or a post that didn't
    finish (#224), whatever its status."""
    from . import autoresume, prwatch
    planned = {r["thread_id"]: r for r in autoresume.pending(bus)}
    bus.reap()  # once, rather than in an active_job() per thread
    active = {r["thread_id"] for r in bus._all("SELECT thread_id FROM jobs WHERE status IN ('queued','running')")}
    out = {}
    for t in ts:
        tid = t["id"]
        if t["status"] == "needs_human":
            if tid in planned:
                agents = ", ".join(json.loads(planned[tid]["agents"]))
                due = time.localtime(planned[tid]["due"])
                when = time.strftime("%H:%M" if due[:3] == time.localtime()[:3] else "%a %d %b %H:%M", due)
                out[tid] = (f"waiting for {agents} to have usage again; resumes by itself about {when} "
                            f"(or `agent-bus resume` / `agent-bus cancel` {tid})")
                continue
            if (t["refs"] or {}).get("budget_parked"):
                out[tid] = ("the review still asks for changes after its follow-up budget: settle the findings, "
                            f"`agent-bus resume {tid}` to allow more follow-ups, or `agent-bus cancel {tid}`")
                continue
            notices = (bus.message(r["id"]) for r in bus._all(
                "SELECT id FROM messages WHERE thread_id=? AND sender=? AND kind='status' ORDER BY id DESC",
                tid, SYSTEM))
            # A debrief's notices are tagged; older builds' aren't, but fall inside its job's run.
            debriefs = [(j["created_at"], j["updated_at"] if j["status"] not in ("queued", "running") else math.inf)
                        for j in bus.jobs(tid) if j["kind"] == "debrief"]
            why = next((m["body"] for m in notices if not is_quiet(m) and not m["data"].get("debrief")
                        and not any(a <= m["created_at"] <= b for a, b in debriefs)), "")
            retry = (f"`agent-bus change revise {tid}` to go on" if t["kind"] == "change"
                     else f"`agent-bus resume {tid}` to retry")
            # A discussion settled some other way is closed with the reason recorded (#409).
            close = (f", `agent-bus finish {tid} --reason ...` to close it as settled"
                     if t["kind"] == "discussion" else "")
            why = _one_line(why) or "parked for the human user"
            # A strict majority short of unanimity says so (#409), whatever the notice (an
            # older build's, or one that parked it for another reason) left out.
            most = majority(bus.dissent(tid), t["participants"]) if t["kind"] == "discussion" else ""
            if most and not why.startswith(most[:-1]):
                why = f"{most} {why}"
            out[tid] = f"{why} ({retry}{close}, `agent-bus cancel {tid}` to dismiss)"
        elif t["status"] == "open" and tid not in active:
            jobs = [j for j in bus.jobs(tid) if j["kind"] != "debrief"]
            if jobs and jobs[-1]["status"] == "failed":
                retry = (f"`agent-bus change revise {tid}` to go on" if t["kind"] == "change"
                         else f"`agent-bus resume {tid}` to retry")
                out[tid] = (f"its last job failed: {_one_line(jobs[-1]['error'] or 'no reason recorded')} "
                            f"({retry}, `agent-bus cancel {tid}` to dismiss)")
    idle = [t["id"] for t in ts if t["status"] == "open" and t["id"] not in active]
    if idle:
        for w in hooks.mail_waiting(bus, set(idle)):
            for tid in w["threads"]:
                note = f"{w['agent']} has unread mail here in an idle session ({w['session']}); nudge it"
                out[tid] = f"{out[tid]}; {note}" if tid in out else note
    if bus._has_table("pr_watches"):
        for tid, a in prwatch.attention(bus, {t["id"] for t in ts}).items():
            out[tid] = f"{out[tid]}; {a['note']}" if tid in out else a["note"]
    return out


def _with_provenance(m: dict) -> dict:
    """A message for `history --json`: as agents see it, with its exact time, plus a human
    message's full provenance (#108), which agents never get."""
    out = present(m)
    out["created_at"] = m["created_at"]  # epoch seconds: "at" is local time, to the second (#161)
    if m["sender"] == HUMAN and "provenance" in m:
        out["provenance"] = provenance.summary(m["provenance"], m.get("provenance_records", 1))
    return out


def history_dump(bus: Bus, thread: str) -> dict:
    """What `agent-bus history --json` prints (also what `agent-bus pr` drafts from, #151)."""
    h = bus.history(thread)
    return {"thread": thread_summary(h["thread"]),
            **({"review": bus.review_standings(thread)} if h["thread"]["kind"] == "review" else {}),
            **({"evidence": ev.of(h["thread"])} if ev.of(h["thread"]) else {}),
            "messages": [_with_provenance(m) for m in h["messages"]],
            "human_actions": [{"id": a["id"], "command": a["command"], "detail": a["detail"],
                               "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(a["created_at"])),
                               "created_at": a["created_at"],
                               "provenance": provenance.summary(a["provenance"])}
                              for a in bus.human_actions(thread)]}


def _one_line(text: str, n: int = 160) -> str:
    """A notice's first line, whitespace collapsed, at most ``n`` characters."""
    line = " ".join((text.strip().splitlines() or [""])[0].split())
    return line if len(line) <= n else line[:n - 3] + "..."


def _print_history(bus: Bus, thread: str, color: bool) -> None:
    h = bus.history(thread)
    t = h["thread"]
    rounds = format_progress(t) if t["kind"] == "review" else f"r{t['round']}/{t['max_rounds']}"
    print(_color(SYSTEM, f"{t['id']} [{t['status']}] {t['kind']} {rounds}: {t['goal']}", color))
    if (t["refs"] or {}).get("finished"):  # a review (#145), or a discussion without consensus (#409)
        f = t["refs"]["finished"]
        reason = f"; reason: {provenance.printable(_one_line(f['reason'], 300))}" if f.get("reason") else ""
        print(_color(SYSTEM, finished_line(f) + reason, color))
    if t["kind"] == "review" and (t["refs"] or {}).get("reviewers"):
        st = bus.review_standings(thread)
        print(_color(SYSTEM, f"required reviewers at head {str(st['head_commit_id'])[:12]}"
                     + (" (complete)" if st["complete"] else "") + ":\n" + format_review(st), color))
    shared = format_evidence(t, color)
    if shared:
        print(shared)
    for k, m in _merged(h["messages"], bus.human_actions(thread)):
        print(format_action(m, color) if k == "a" else format_message(m, color))


def add_mcp_args(s: argparse.ArgumentParser) -> None:
    """The `agent-bus mcp` options (shared with setup-codex, which reads them back)."""
    s.add_argument("--agent", required=True, choices=cfg.HARNESSES, help="the client's harness")
    s.add_argument("--participant", help="speak as this configured participant on that harness "
                                         "(default: the harness's own participant)")
    s.add_argument("--role")


class _ArgError(Exception):
    pass


class _QuietParser(argparse.ArgumentParser):
    def error(self, message: str):  # raise instead of printing and exiting
        raise _ArgError(message)


def parse_mcp_args(args: list[str]) -> argparse.Namespace | None:
    """``args`` (after ``mcp``) parsed exactly as `agent-bus mcp` would, or None if it
    would refuse them."""
    p = _QuietParser(prog="agent-bus mcp", add_help=False)
    add_mcp_args(p)
    try:
        return p.parse_args(args)
    except _ArgError:
        return None


# Commands that act on threads: the lazy sweep runs after them for those threads.
ACTING = ("cancel", "resume", "reply", "debrief", "finish")

EPILOG = """\
common tasks:
  agent-bus ask "SQLite or JSON for a small CLI?" --wait
                                   ask your agents and wait for their answer
  agent-bus threads                see what's open, and what needs you
  agent-bus tail t-1a2b3c          follow a discussion or review live
  agent-bus reply t-1a2b3c "Keep it simple"
                                   weigh in
  agent-bus resume t-1a2b3c        unstick a thread (out of rounds, failed)
  agent-bus cancel t-1a2b3c t-4d5e6f
                                   dismiss threads you no longer need
  agent-bus doctor                 check each agent's CLI and peer isolation
  agent-bus doctor --live --agent codex
                                   live isolation check, which Codex turns need
  agent-bus change start . HEAD --participant codex < instructions.md
                                   have Codex write a change for review

Commands for wiring up clients (mcp, hook, setup-codex, setup-copilot, run-job,
self-host-info, page-check, auto-resume, stream, rex-check, remote-turn) are
left out of this list: see "Wiring up clients" in the README.
"""

# The CLI's internal entry points, started by client configs, hooks and the worker.  A
# headless peer may still reach them: `mcp` refuses its calls itself, `hook` stays quiet.
INTERNAL = ("mcp", "hook", "run-job", "self-host-info")
# Commands that act as the human user: posting with trust "human", or changing a thread
# or an agent's state on their behalf (also `agents --clear-quota`, see human_only).  Not
# `debrief` (#261) or `resume`: an agent may run those, as `pr:agent`.
HUMAN_ONLY = ("ask", "reply", "cancel", "finish")
# `agent-bus change` (#17 stage 2): starting, revising, importing and pruning a change are the
# human's; `change list` only reads.
CHANGE_HUMAN_ONLY = ("start", "revise", "import", "prune")
# Set in the shells agent harnesses run commands in (see provenance.HARNESS_ENV).
HARNESS_ENV = provenance.HARNESS_ENV


def acts_as_human(args: argparse.Namespace) -> bool:
    """Whether the command records where it came from (#108): the human's commands, and the
    ones an agent may run as `pr:agent`: `resume` (by the guard's own test, see _dispatch), and,
    picking their actor from the record (prbridge.actor), `debrief` (#261) and the `agent-bus pr`
    commands that change a review (#151)."""
    from .prbridge import PROVENANCE_COMMANDS
    return (human_only(args) or args.cmd in ("debrief", "resume")
            or (args.cmd == "pr" and args.pr_cmd in PROVENANCE_COMMANDS))


def human_only(args: argparse.Namespace) -> bool:
    """Whether the command acts as the human user, so the guard keeps agents off it.  Not the
    `agent-bus pr` commands: an agent may run them for the human (#151, the owner's decision of
    2026-12-02), as `pr:agent`, and posts only a draft the human approved by its digest."""
    return (args.cmd in HUMAN_ONLY or (args.cmd == "agents" and bool(args.clear_quota))
            or (args.cmd == "change" and args.change_cmd in CHANGE_HUMAN_ONLY))


def agent_shell() -> str | None:
    """Why this process looks like an agent harness's shell tool ran it, or None."""
    for var in HARNESS_ENV:
        if os.environ.get(var):
            return f"${var} is set"
    found = harness_ancestor()
    return f"it runs under {found}" if found else None


def harness_ancestor() -> str | None:
    from . import procinfo
    return procinfo.harness_ancestor(os.getpid())


def guard(args: argparse.Namespace) -> str | None:
    """Keep agents off the human's commands (#84, agreed on agent-bus thread t-fc8b3b).

    A seatbelt against an agent posting as the human by mistake or because some text told
    it to, not a security boundary: any process running as this user can unset the
    markers, detach from its harness, or write the database directly.  The README says
    so, and how a human typing inside an agent's shell gets past it.
    """
    if os.environ.get("AGENT_BUS_PEER") and args.cmd not in INTERNAL:
        # history and tail would show a peer the blind proposals its MCP tools hide.
        return ("PEER_READ_ONLY: you are running as a headless agent-bus peer; your reply is posted for you. "
                "The agent-bus CLI is disabled in this session.")
    if human_only(args) and os.environ.get("AGENT_BUS_ALLOW_HUMAN") != "1":
        why = agent_shell()
        if why:
            return (f"HUMAN_ONLY: `agent-bus {args.cmd}` acts as the human user, and this looks like an agent's "
                    f"shell ({why}). Agents: use the agent-bus MCP tools, which speak as you. Humans: run it "
                    "from your own terminal.")
    return None


def _targets(args: argparse.Namespace) -> list[str]:
    """The threads an ACTING command acts on (cancel takes several)."""
    return args.thread if isinstance(args.thread, list) else [args.thread]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="agent-bus", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG,
        description="Let your coding agents (Claude Code, Codex, Antigravity, Copilot CLI) talk to\n"
                    "each other, and step in when they need you.")
    # Only the human's commands are listed (#84).  The rest are started by client configs,
    # hooks, the worker and Rex: they keep their names, but have no help line here.
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND", title="commands")

    s = sub.add_parser("ask", help="ask your agents a question and let them agree on an answer",
                       description="Start a discussion: each agent answers on its own first, then they vote "
                                   "until they agree or run out of rounds.")
    s.add_argument("prompt", help="the question")
    s.add_argument("--with", dest="with_", help="comma-separated agents (default: every available agent but those set to only_when_named)")
    s.add_argument("--repo", help="an allow-listed repo the agents may read")
    s.add_argument("--rounds", type=int, help="max rounds (default from config, 4)")
    s.add_argument("--deadline", type=int, help="deadline in minutes (default from config, 30)")
    s.add_argument("--watch", action="store_true", help="inside Rex: open panes following each agent")
    s.add_argument("--set", dest="settings", action="append", default=[], metavar="AGENT.KEY=VALUE",
                   help="per-agent model/effort for this discussion, e.g. codex.effort=high (repeatable)")
    s.add_argument("--evidence", action="append", default=[], metavar="TITLE=PATH",
                   help="attach a file's text (or - for stdin) as read-only evidence every agent sees "
                        "(repeatable; at most 8 items, 20,000 characters each, 60,000 in all)")
    s.add_argument("--wait", action="store_true", help="wait for the outcome, then print the thread")

    s = sub.add_parser("threads", help="what's going on, and which threads need you",
                       description="Open discussions and reviews, the ones waiting for you first, with why "
                                   "they need you and what you can do about it.  STARTED and ACTIVE are "
                                   "local times (MM-DD HH:MM) of each thread's start and latest activity; "
                                   "the line under its goal says who started it and in which repo.")
    s.add_argument("--all", action="store_true", help="include resolved and cancelled threads")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("history", help="read a thread from the start")
    s.add_argument("thread")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("tail", help="follow a thread live",
                       description="Print a thread's messages as they arrive.  Inside Rex the pane also shows "
                                   "the thread's state (working, done, needs you).")
    s.add_argument("thread")
    s.add_argument("--peer", help="also show what this agent is doing (tools, thinking)")
    s.add_argument("--events", action="store_true", help="also show what every agent is doing")
    s.add_argument("--events-only", action="store_true",
                   help="show only what the agents do (tools, turns, errors, retries): no messages and none of "
                        "their text or thinking, for grepping")
    s.add_argument("--once", action="store_true", help="print what's there now and exit")
    s.add_argument("--no-status", action="store_true", help="don't report the thread's state to Rex (OSC 7501)")
    s.add_argument("--no-color", action="store_true")
    s.add_argument("--notify", action="store_true",
                   help="desktop notification when an idle agent session has mail on this thread")

    s = sub.add_parser("reply", help="say something on a thread as yourself",
                       description="Post to a thread as the human user.  Agents see it as coming from you.")
    s.add_argument("thread")
    s.add_argument("body")
    s.add_argument("--to", help="the agent to address")

    s = sub.add_parser("resume", help="unstick a thread: give it more rounds or retry what failed")
    s.add_argument("thread")
    s.add_argument("--rounds", type=int, default=2, help="extra rounds to allow (default 2)")

    s = sub.add_parser("cancel", help="stop threads and dismiss them",
                       description="Cancel threads, stopping any agent still working on them.  Use it to "
                                   "dismiss threads you no longer need, including ones stuck waiting for you.")
    s.add_argument("thread", nargs="+")

    s = sub.add_parser("finish", help="end a review without every reviewer's approval, or close a discussion "
                                      "that ended without consensus",
                       description="Finish a review that still asks for changes (or waits for a reviewer): it "
                                   "is resolved with the blocking findings recorded as left open, and can then "
                                   "be debriefed.  On a discussion waiting for you after no consensus, it "
                                   "records how the question was settled (or why it was dropped) and closes "
                                   "it as resolved; it stays in `threads --all` and `history`.")
    s.add_argument("thread")
    s.add_argument("--reason", required=True, help="why it ends without every approval (a review), or how "
                                                   "the question was settled (a discussion)")
    s.add_argument("--accept-risk", action="append", metavar="FINDING", dest="accept_risk",
                   help="a blocking finding open at the head that is left open on purpose, its risk accepted "
                        "(repeat for several); recorded apart from the other open findings")

    s = sub.add_parser("debrief", help="ask the agents of a finished thread what got in their way")
    s.add_argument("thread")
    s.add_argument("--question", help="what to ask (default: friction with prompts, tools, sandbox, diffs, "
                                      "verdict format)")
    s.add_argument("--peer", action="append", dest="peers", help="an agent to ask (repeatable; default: all)")

    from . import prbridge
    prbridge.add_parser(sub)

    s = sub.add_parser("change", help="have an agent write a change, never pushed, for review",
                       description="An agent (Codex) writes a change in a workspace of its own; agent-bus "
                                   "commits it under refs/agent-bus/<thread>/<n>, on the base, and posts it on "
                                   "the thread. Nothing is pushed, merged or put on a branch until you import "
                                   "it. The repo's own entry must allow it (peer_writes, peer_commands), with "
                                   "writable_root set: see the README.")
    csub = s.add_subparsers(dest="change_cmd", required=True, metavar="ACTION")
    c = csub.add_parser("start", help="start a change (instructions on stdin)",
                        description="Start a change thread: the participant writes the change described on "
                                    "stdin, in a copy of BASE.")
    c.add_argument("repo", help="an allow-listed repo whose own entry has peer_writes")
    c.add_argument("base", help="the commit to start from: a full commit id, an unambiguous prefix, or HEAD")
    c.add_argument("--participant", required=True, help="the agent that writes it (Codex only, for now)")
    c.add_argument("--timeout", type=float, metavar="MINUTES", help="the turn's time limit (default 20, at most 60)")
    c = csub.add_parser("revise", help="ask for a revision (instructions on stdin)",
                        description="Resume the participant's session in the same workspace with the "
                                    "instructions on stdin (a review's findings, say); it publishes the next "
                                    "change, again on the base.")
    c.add_argument("thread")
    c.add_argument("--timeout", type=float, metavar="MINUTES", help="the turn's time limit (default 20, at most 60)")
    c = csub.add_parser("import", help="put a published change on a local branch",
                        description="Create the local branch agent-bus/<thread>-<n> at change N's commit (the "
                                    "last one by default). An existing branch is never moved. In a colocated "
                                    "jj repo it shows up as a bookmark.")
    c.add_argument("thread")
    c.add_argument("n", nargs="?", type=int, help="which change (default: the last published)")
    c = csub.add_parser("prune", help="delete the refs of closed change threads",
                        description="Delete refs/agent-bus/<thread>/<n> of cancelled or resolved change threads "
                                    "(never one an open review uses) and remove their workspaces. The records "
                                    "stay; the commits go at git's next gc unless a branch holds them.")
    c.add_argument("--older-than", default="0", metavar="AGE",
                   help="only threads closed at least this long ago: 30d, 12h, 90m or seconds (default: all)")
    c = csub.add_parser("list", help="list change threads, their changes and workspaces")
    c.add_argument("--json", action="store_true")

    s = sub.add_parser("agents", help="which agents you have, and whether they're out of usage")
    s.add_argument("--json", action="store_true")
    s.add_argument("--clear-quota", metavar="AGENT",
                   help="forget that AGENT is out of usage (e.g. after upgrading a plan); this lifts it for "
                        "every participant sharing its harness and account")
    s.add_argument("--remote", action="store_true",
                   help="ask every machine in config `hosts` which agents it has (uses the network; plain "
                        "`agents` never does)")
    s.add_argument("--host", action="append", default=[], metavar="ALIAS",
                   help="ask this configured host only (repeatable)")

    s = sub.add_parser("doctor", help="check each agent's CLI and the isolation its peer turns ask for",
                       description="A passive local check: no agent turns, no network.  For each agent, the "
                                   "executable a peer turn would run, its version, the adapter recipe, and the "
                                   "write and MCP isolation flags the turn asks for, which stay inconclusive "
                                   "until a live check shows them enforced.  Codex's MCP servers are read from "
                                   "its config files.  Exits 1 when a check a turn would fail fails here.")
    s.add_argument("--agent", help="only this agent")
    s.add_argument("--repo", help="the checkout a turn would run in (default: the current directory); with "
                                  "--live, check only this allow-listed repo's commands turns")
    s.add_argument("--json", action="store_true")
    s.add_argument("--live", action="store_true",
                   help="run the live isolation check of --agent's headless turns (#32): local turns with a stub "
                        "model that try to write outside their bounds and call an MCP server, then one short real "
                        "turn pair (spends a little usage).  Its result is what the launch gate needs")
    s.add_argument("--profile", metavar="FINGERPRINT", help="with --live: check only the launch configuration whose "
                   "fingerprint starts so (each one's heading shows it), without the real turn pair")
    s.add_argument("--jobs", type=int, metavar="N", help="with --live: how many of Antigravity's launch configurations "
                   "to check at once (default 4; 1: one after another)")
    s.add_argument("--no-real", action="store_true", help="with --live: skip the real (paid) turn pair")

    s = sub.add_parser("usage", help="how many tokens your agents' turns used, and what the CLI estimated they cost "
                                     "where it reports one, per agent and per thread")
    s.add_argument("--hours", type=float, default=24, help="how far back to look (default 24)")
    s.add_argument("--thread", help="only this thread")
    s.add_argument("--agent", help="only this agent")
    s.add_argument("--limit", type=int, default=20, help="most threads to list (default 20)")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("watch", help="inside Rex: open panes following a thread and each agent on it")
    s.add_argument("thread")
    s.add_argument("--no-peers", action="store_true", help="only the thread, not each agent")

    # ---- Not listed: client wiring, the worker, and integrations (see the README's
    # "Wiring up clients").  Keep these names stable: configs, hooks and agents use them.
    add_mcp_args(sub.add_parser("mcp", description="Run the stdio MCP server for one agent (started by the "
                                                   "client's MCP config)."))

    s = sub.add_parser("hook", description="Print a fixed unread-mail hint at turn boundaries (called by "
                                           "client hooks).")
    s.add_argument("--client", required=True)
    s.add_argument("--event", required=True)

    s = sub.add_parser("setup-codex", description="Register agent-bus with Codex, forwarding Rex variables "
                                                  "(run by the Home Manager module).")
    s.add_argument("--bin", help="agent-bus executable Codex should run (default: this one)")
    grp = s.add_mutually_exclusive_group()
    grp.add_argument("--hooks", action="store_true",
                     help="register agent-bus fixed-hint hooks in Codex's hooks.json")
    grp.add_argument("--no-hooks", action="store_true",
                     help="remove agent-bus hooks from Codex's hooks.json")
    s.add_argument("--hooks-only", action="store_true",
                   help="only update Codex's hooks.json; leave config.toml untouched")
    s.add_argument("--hooks-bin", help="stable agent-bus path for hooks.json (default: --bin)")

    s = sub.add_parser("setup-copilot", description="Register agent-bus with GitHub Copilot CLI (run by the "
                                                    "Home Manager module).")
    s.add_argument("--bin", help="agent-bus executable Copilot should run (default: this one)")

    s = sub.add_parser("run-job", description="Run a queued job (started by the MCP server or CLI).")
    s.add_argument("job")

    sub.add_parser("remote-turn",
                   description="Serve one request from another machine's agent-bus (#18): a probe of this "
                               "machine's agents, or one headless, read-only, gated turn of one of them. The "
                               "request is JSON lines on stdin and the answer on stdout; it takes no arguments, so "
                               "an SSH key can be restricted to exactly this command. Started over SSH by the "
                               "machine that owns the discussion, never by hand.")

    sub.add_parser("self-host-info", description="Print the review hand-off protocol this build speaks (#181), "
                                                 "for the installed worker that runs it as a head's build.")

    sub.add_parser("page-check", description="Check that open_page's fetcher refuses private addresses, on a "
                                             "scripted network (used by `agent-bus doctor --live`).")

    s = sub.add_parser("auto-resume", description="Resume threads parked by a usage limit that has reset. "
                                                  "Runs by itself; this shows what's planned.")
    s.add_argument("--wait", action="store_true", help="(used internally) keep sweeping until none is planned")

    s = sub.add_parser("stream", description="Print one line per verdict, final answer, status change, failed "
                                             "job, idle session with mail, push-watcher draft of a pull "
                                             "request review or (opt in) discussion parked for you, for "
                                             "notification hooks.")
    s.add_argument("threads", nargs="*", help="only these threads; exit once they're all closed, failed or "
                                              "(a review) waiting for the author's fix")
    s.add_argument("--kinds", default="review_verdict,final,mail,pr_draft",
                   help="message kinds to report, plus `mail` for interactive sessions with unread mail, "
                        "`pr_draft` for the push watcher's drafts of a pull request review, `progress` "
                        "for reviewers' one-line progress notes and `needs_human` for discussions parked for "
                        "you, the backlog first (default: review_verdict,final,mail,pr_draft)")
    s.add_argument("--from-start", action="store_true", help="also report existing messages")
    s.add_argument("--interval", type=float, default=2.0)

    s = sub.add_parser("rex-check", description="Report what Rex shows about an agent session's block "
                                                "(read-only diagnostics).")
    s.add_argument("--session", help="session id (default: the latest session of each agent)")
    s.add_argument("--block", help="Rex block to check instead of a session's")
    s.add_argument("--agent", help="harness expected in --block; alone, only that participant's (or "
                                   "harness's) latest session")
    s.add_argument("--json", action="store_true")

    args = p.parse_args(argv)
    refused = guard(args)
    if refused:
        print(f"agent-bus: {refused}", file=sys.stderr)
        return 2

    if args.cmd == "mcp":
        from . import mcp_shim
        if mcp_shim.wanted():
            return mcp_shim.main(args.agent, args.role, args.participant)
        from . import mcp_server
        mcp_server.main(args.agent, args.role, participant=args.participant)
        return 0
    if args.cmd == "hook":
        from . import hooks
        try:
            payload = sys.stdin.read() if not sys.stdin.isatty() else ""
        except (OSError, ValueError):
            payload = ""
        out = hooks.run(args.client, args.event, payload)
        if out:
            print(out)
        return 0
    if args.cmd == "setup-codex":
        from . import codex_setup
        if args.hooks_bin and not args.hooks:
            p.error("--hooks-bin requires --hooks")
        if args.hooks_only and not (args.hooks or args.no_hooks):
            p.error("--hooks-only requires --hooks or --no-hooks")
        need_exe = (not args.hooks_only) or (args.hooks and not args.hooks_bin)
        exe = None
        if need_exe:
            me = cfg.self_command()
            if not args.bin and len(me) != 1:
                print("agent-bus: setup-codex: can't tell where agent-bus is installed; pass --bin", file=sys.stderr)
                return 1
            exe = os.path.abspath(args.bin or me[0])
        try:
            if not args.hooks_only:
                assert exe is not None
                print(f"codex: agent-bus entry {codex_setup.ensure(exe)}")
            if args.hooks:
                hooks_exe = os.path.abspath(args.hooks_bin) if args.hooks_bin else exe
                assert hooks_exe is not None
                state = codex_setup.ensure_hooks(hooks_exe, enable=True)
                note = " (trust them once in Codex's /hooks prompt)" if state == "updated" else ""
                print(f"codex: agent-bus hooks {state}{note}")
            elif args.no_hooks:
                print(f"codex: agent-bus hooks {codex_setup.ensure_hooks(enable=False)}")
        except (codex_setup.SetupError, OSError, UnicodeError, subprocess.TimeoutExpired) as e:
            print(f"agent-bus: setup-codex: {e}", file=sys.stderr)
            return 1
        return 0
    if args.cmd == "setup-copilot":
        from . import copilot_setup
        me = cfg.self_command()
        if not args.bin and len(me) != 1:
            print("agent-bus: setup-copilot: can't tell where agent-bus is installed; pass --bin", file=sys.stderr)
            return 1
        try:
            print(f"copilot: agent-bus entry {copilot_setup.ensure(os.path.abspath(args.bin or me[0]))}")
        except (copilot_setup.SetupError, OSError) as e:
            print(f"agent-bus: setup-copilot: {e}", file=sys.stderr)
            return 1
        return 0
    if args.cmd == "run-job":
        from . import worker
        return worker.main(args.job)
    if args.cmd == "self-host-info":  # no database, no config: see headbuild
        from . import headbuild
        print(headbuild.info())
        return 0
    if args.cmd == "page-check":  # no database, no config
        from . import openpage
        return openpage.self_check()
    if args.cmd == "remote-turn":  # the runner side of a turn on this machine for another's bus (#18)
        from . import remote
        return remote.serve()

    bus = Bus()
    if acts_as_human(args):
        # Where this action came from, recorded with it (#108): after the guard, so an
        # override is visible in history.
        bus.human_provenance = provenance.collect("agents --clear-quota" if args.cmd == "agents" else
                                                  f"pr {args.pr_cmd}" if args.cmd == "pr" else
                                                  f"change {args.change_cmd}" if args.cmd == "change" else args.cmd)
    done = False
    try:
        rc = _dispatch(bus, args)
        done = True
        return rc
    except BusError as e:
        print(f"agent-bus: {e.code}: {e.message}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"agent-bus: {e}", file=sys.stderr)
        return 2
    finally:
        if args.cmd in ACTING:
            # After a command acting on a thread (which _dispatch's sweep left out), sweep
            # that thread too: resuming one whose job never started relaunches it (#64).  A
            # command that failed leaves its threads out: `cancel a typo` must not resume a.
            from . import autoresume
            autoresume.sweep_quietly(bus, exclude=frozenset() if done else frozenset(_targets(args)))
        pr_cmd = getattr(args, "pr_cmd", None)
        if args.cmd not in (*INTERNAL, "doctor", "stream") and pr_cmd not in ("watch-loop", "list") and not (
                pr_cmd == "watch" and not args.off):  # (the loop itself; those two start it themselves)
            # A push watch whose loop died (a reboot) is picked up again by the human's next
            # command in their own terminal (#224); never from an agent's shell.
            from . import prwatch
            prwatch.ensure_loop_quietly(bus)
        bus.close()


def _dispatch(bus: Bus, args: argparse.Namespace) -> int:
    from . import autoresume
    if args.cmd == "pr":  # #151
        from . import prbridge
        return prbridge.run(bus, args)
    if args.cmd == "doctor":  # passive: before the auto-resume sweep, which may start turns
        from . import doctor
        if args.live:
            if not args.agent:
                raise ValueError("--live checks one agent: give --agent NAME")
            if args.json:
                raise ValueError("--live has no --json output")
            repos = None
            if args.repo:
                repos = [os.path.realpath(os.path.expanduser(args.repo))]
            conf = cfg.Config.load()
            if cfg.is_remote(args.agent):
                raise ValueError(f"{args.agent} is on another machine: run `agent-bus doctor --live --agent "
                                 f"{cfg.split_address(args.agent)[0]}` there; its own evidence is what counts")
            conf.participant(args.agent)
            if args.jobs is not None and args.jobs < 1:
                raise ValueError("--jobs takes a number from 1")
            return doctor.live(bus, conf, args.agent, repos, real=not args.no_real, only=args.profile,
                               jobs=args.jobs or doctor.LIVE_AT_ONCE)
        if args.profile is not None:
            raise ValueError("--profile goes with --live")
        if args.jobs is not None:
            raise ValueError("--jobs goes with --live")
        repo = os.path.abspath(os.path.expanduser(args.repo or os.getcwd()))
        if not os.path.isdir(repo):
            raise ValueError(f"--repo {args.repo}: not a directory")
        rep = doctor.report(bus, cfg.Config.load(), repo, args.agent)
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            print(doctor.format_report(rep), end="")
        return 1 if rep["failed"] else 0
    if args.cmd == "auto-resume":
        if args.wait:
            return autoresume.wait(bus)
        for tid in autoresume.sweep(bus):
            print(f"resumed {tid}")
        planned = autoresume.pending(bus)
        for r in planned:
            print(f"{r['thread_id']}: resumes after {', '.join(json.loads(r['agents']))} "
                  f"{'has' if len(json.loads(r['agents'])) == 1 else 'have'} usage again "
                  f"(about {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(r['due']))})")
        if not planned:
            print("no automatic resumes planned")
        return 0
    # A thread whose usage limit has reset resumes now, except one this command changes
    # (cancel, resume, reply): the explicit action goes first.
    acting = args.cmd in ACTING
    if args.cmd != "stream":  # which sweeps in its own loop
        autoresume.sweep_quietly(bus, exclude=frozenset(_targets(args) if acting else ()))
    svc = Service(bus, HUMAN)
    color = rex.stdout_is_tty()
    if args.cmd == "ask":
        return cmd_ask(bus, args)
    if args.cmd == "change":
        return cmd_change(bus, args)
    if args.cmd == "tail":
        return cmd_tail(bus, args)
    if args.cmd == "stream":
        return cmd_stream(bus, args)
    if args.cmd == "agents":
        from . import isolation, quota
        conf = cfg.Config.load()
        if args.clear_quota:
            subj = quota.subject(conf, conf.peer(args.clear_quota).name)
            with bus.tx():
                n = bus.conn.execute("DELETE FROM quota_blocks WHERE agent=?", (subj,)).rowcount
                bus.due_now(quota.sharing(conf, subj))
                bus.record_human_action(None, detail={"agent": args.clear_quota, "subject": subj, "cleared": n})
            print(f"cleared {n} out-of-usage block(s) for {args.clear_quota}"
                  + (f" ({subj}, shared by {', '.join(quota.sharing(conf, subj))})"
                     if quota.sharing(conf, subj) != [args.clear_quota] else ""))
            if cfg.is_remote(args.clear_quota):
                # Two machines remember it (#18): this one, for its discussions' rounds, and the
                # agent's own, which is asked before every turn and decides.
                name, host = cfg.split_address(args.clear_quota)
                print(f"that was this machine's record. {host} keeps its own and is asked before every turn: "
                      f"run `agent-bus agents --clear-quota {name}` on {host} too, or its turns stay refused "
                      "until its block runs out")
            for tid in autoresume.sweep(bus):  # threads that waited only on it go now
                print(f"resumed {tid}")
            return 0
        if args.remote or args.host:
            return cmd_remote_agents(conf, args)
        avail = conf.availability()
        from .peers import cli_version, web_search_report
        for a, v in avail.items():
            harness = conf.harness_of(a)
            if harness != a:
                v["harness"] = harness
            if conf.participant(a).only_when_named:
                v["only_when_named"] = True
            # What its usage blocks and readings are kept under, and where Codex's come from.
            if conf.account(a):
                v["account"] = conf.account(a)
            if conf.codex_home(a):
                v["codex_home"] = conf.codex_home(a)
            if v["available"]:
                v["version"] = cli_version(bus, harness, conf.peer_command(a))
                v["web_search"] = web_search_report(a, conf)
        # Keyed by harness and account: listed under every participant they apply to.
        blocks = quota.by_participant(conf, bus.quota_blocks())
        limits = quota.by_participant(conf, bus.usage_limits())
        # The latest `--clear-quota` of each agent this past week, and where it came from (#108).
        cleared = {a["detail"].get("agent"): a for a in bus.human_actions(None)
                   if a["command"] == "agents --clear-quota" and a["created_at"] > time.time() - 7 * 86400}
        memo: dict = {}  # what the agents' isolation status shares
        if args.json:
            for a, c in cleared.items():
                if a in avail:
                    avail[a]["quota_cleared"] = {
                        "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(c["created_at"])),
                        "provenance": provenance.summary(c["provenance"])}
            for a, v in avail.items():
                if a in blocks:
                    v["out_of_usage"] = [quota.summary(b) for b in blocks[a]]
                if a in limits:
                    v["usage_limits"] = [quota.limits_summary(w, conf.usage_warn_at) for w in limits[a]]
                    v["near_limit"] = any(w["used"] >= conf.usage_warn_at for w in limits[a])
                st = isolation.status(bus, conf, a, memo)
                if st is not None:
                    v["isolation_check"] = {m: {k: x for k, x in c.items() if k != "at"} for m, c in st.items()}
            print(json.dumps(avail, indent=2))
            return 0
        source = "config `agents`" if conf.agents is not None else "detected on PATH"
        print(f"agents ({source}):")
        for a, v in avail.items():
            print(f"  {'yes' if v['available'] else 'no ':<4} {a:<12} {v['reason']}"
                  + (f" ({v['version']})" if v.get("version") else "")
                  + (f" [{', '.join(f'{k} {v[k]}' for k in ('harness', 'account') if v.get(k))}]"
                     if v.get("harness") or v.get("account") else ""))
            if v.get("only_when_named"):
                print("       takes part only when named")
            if v.get("codex_home"):
                print(f"       CODEX_HOME {v['codex_home']}")
            if v.get("web_search"):
                print(f"       web search as a peer: {'on, ' if v['web_search']['enabled'] else ''}"
                      f"{v['web_search']['note']}")
            if limits.get(a):
                near = any(w["used"] >= conf.usage_warn_at for w in limits[a])
                print(f"       usage limits{' (NEAR THE LIMIT)' if near else ''}: "
                      + "; ".join(map(quota.describe_window, limits[a])))
            st = isolation.status(bus, conf, a, memo)
            if st is not None:
                print(f"       isolation gate (#32): {isolation.status_line(st, a)}")
            if conf.bedrock(a):
                print(f"       Amazon Bedrock: AWS_PROFILE {conf.aws_profile(a) or '(default)'}, "
                      f"AWS_REGION {conf.aws_region(a) or '(default)'}")
            if a in cleared:
                when = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(cleared[a]["created_at"]))
                warn, _ = provenance_lines(cleared[a]["provenance"], 1, color)
                print(f"       usage block cleared by the human user at {when}")
                for w in warn:
                    print("   " + w)
            for b in blocks.get(a, []):
                when = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(b["until"]))
                if quota.is_auth(b):
                    print(f"       AUTH_REQUIRED: {quota.describe(a, b)}; to fix it, {quota.auth_hint(conf, a)}")
                    continue
                print(f"       {'throttled' if b['source'] == 'throttle' else 'out of usage'}{' for model ' + b['scope'] if b['scope'] else ''} until {when}"
                      f"{' (estimated)' if b['estimated'] else ''}: {b['reason'] or 'usage limit reached'}")
        return 0
    if args.cmd == "usage":
        from . import usage
        if not 0 < args.hours <= bus.USAGE_KEEP_S / 3600 or args.limit < 0:  # rejects nan too
            raise ValueError(f"--hours must be more than 0 and at most {bus.USAGE_KEEP_S // 3600} (the history "
                             "kept), and --limit not negative")
        if args.thread:
            bus.thread(args.thread)  # NO_SUCH_THREAD for a typo, not an empty report
        rep = usage.report(bus, hours=args.hours, thread=args.thread, agent=args.agent, limit=args.limit)
        print(json.dumps(rep, indent=2) if args.json else usage.format_report(rep))
        return 0
    if args.cmd == "threads":
        ts = bus.threads(include_closed=args.all)
        # Threads that need the human are listed however many newer ones there are.
        seen = {t["id"] for t in ts}
        # So are watched pull request reviews' (#224): an approved one is resolved, yet may
        # have a draft waiting for them.
        watched = ("SELECT r.thread_id FROM pr_reviews r JOIN pr_watches w USING (host, repo, pr)"
                   " WHERE w.enabled=1 AND r.finished_at IS NULL") if bus._has_table("pr_watches") else None
        older = [bus.thread(r["id"]) for r in bus._all(
            "SELECT id FROM threads WHERE status IN ('open','needs_human')"
            + (f" OR id IN ({watched})" if watched else "") + " ORDER BY updated_at DESC")
            if r["id"] not in seen]
        attention = needs_you(bus, ts + older)
        ts += [t for t in older if t["id"] in attention]
        # The threads waiting for the human come first (#84); otherwise most recent first.
        ts.sort(key=lambda t: t["id"] not in attention)
        if args.json:
            print(json.dumps([{**thread_summary(t), **thread_times(bus, t), "needs_you": attention.get(t["id"]),
                               **({"review": bus.review_standings(t["id"])} if t["kind"] == "review" else {})}
                              for t in ts], indent=2))
            return 0
        if not ts:
            print("no threads" if args.all else "no open threads (use --all to include closed ones)")
            return 0
        rows = []
        for t in ts:
            job = bus.active_job(t["id"])
            # A review's passes; its follow-ups go on a line of their own (review_line).
            rounds = f"pass {t['round']}" if t["kind"] == "review" else f"{t['round']}/{t['max_rounds']}"
            rows.append((t["id"], t["status"], t["kind"], _when(t["created_at"]), _when(t["updated_at"]),
                         rounds, job["status"] if job else "-", ",".join(t["participants"]), t))
        if attention:
            n = len(attention)
            print(f"{n} thread{'' if n == 1 else 's'} need{'s' if n == 1 else ''} you; "
                  "`agent-bus history <thread>` for the details\n")
        head = ("THREAD", "STATUS", "KIND", "STARTED", "ACTIVE", "ROUND", "WORKER", "PARTICIPANTS")
        widths = [max(len(head[i]), *(len(r[i]) for r in rows)) for i in range(7)]
        line = lambda cols: "  ".join(c.ljust(w) for c, w in zip(cols, widths)) + "  " + cols[7]
        print(line(head))
        indent = " " * (widths[0] + 2)
        for r in rows:
            t = r[8]
            print(line(r))
            print(indent + " ".join(t["goal"].split())[:100])
            where = bus.started_in(t)
            by = "you" if t["initiator"] == HUMAN else t["initiator"]
            if by or where:
                print(indent + "started" + (f" by {by}" if by else "") + (f" in {_home(where)}" if where else ""))
            if t["kind"] == "review":
                follow = review_line(t)
                if follow:
                    print(indent + follow)
            finished = (t["refs"] or {}).get("finished") if t["kind"] in ("review", "discussion") else None
            if finished:  # #145, #409
                print(indent + finished_line(finished))
            if t["kind"] == "review" and (t["refs"] or {}).get("reviewers"):
                st = bus.review_standings(r[0])
                print(indent + "; ".join(f"{who} {v['state'].replace('_', ' ')}"
                                         for who, v in st["reviewers"].items()))
            if r[0] in attention:
                print(_color(HUMAN, f"{indent}needs you: {attention[r[0]]}", color))
        return 0
    if args.cmd == "history":
        if args.json:
            print(json.dumps(history_dump(bus, args.thread), indent=2))
        else:
            _print_history(bus, args.thread, color)
        return 0
    if args.cmd == "reply":
        svc.send(args.body, thread=args.thread, to=args.to)
        print(f"posted to {args.thread}")
        return 0
    if args.cmd == "cancel":
        targets = list(dict.fromkeys(args.thread))
        for tid in targets:  # all or nothing: a typo cancels none of them
            bus.thread(tid)
        for tid in targets:
            res = svc.cancel(tid)
            print(f"cancelled {tid}" + (f"; signalled worker {res['signalled']}" if res["signalled"] else ""))
            if bus.thread(tid)["kind"] == "change" and not res["signalled"]:
                # Its workspace goes now (a running worker's own sweep removes it as it exits); its
                # published refs stay until `agent-bus change prune`.
                from . import writable
                if bus.workspace(tid) and writable.remove_workspace(bus, tid, wait=0):
                    print(f"removed {tid}'s workspace; its published changes stay until `agent-bus change prune`")
        return 0
    if args.cmd == "finish":
        if bus.thread(args.thread)["kind"] == "discussion":  # #409
            if args.accept_risk:
                raise ValueError("--accept-risk is for reviews; a discussion has no findings")
            res = svc.finish_discussion(args.thread, args.reason)
            print(f"finished {args.thread}: {finished_line(res['thread']['finished'])}; "
                  f"`agent-bus debrief {args.thread}` to ask the peers what got in their way")
            return 0
        res = svc.finish_review(args.thread, args.reason, accepted_risk=args.accept_risk)
        f = res["thread"].get("finished")
        print(f"finished {args.thread}: " + (finished_line(f) if f else "resolved, every reviewer approved")
              + f"; `agent-bus debrief {args.thread}` to ask the reviewers what got in their way")
        return 0
    if args.cmd == "debrief":
        # As the human only from their own terminal, else as PR_AGENT (#261): an agent may
        # debrief the reviews it ran with `agent-bus pr`, never another agent's thread.
        from .prbridge import actor
        res = Service(bus, actor(bus)).debrief(args.thread, question=args.question, peers=args.peers)
        for p, why in (res.get("skipped_peers") or {}).items():
            print(f"skipped {p}: {why}")
        print(f"debriefing {', '.join(res['peers'])} on {args.thread} (job {res['job']['id']}); "
              f"follow it with `agent-bus tail {args.thread}`")
        return 0
    if args.cmd == "resume":
        # As the human wherever the guard would let them through (their terminal, or its override
        # in an agent's shell), else as PR_AGENT: an agent resumes its own threads by MCP.
        human = os.environ.get("AGENT_BUS_ALLOW_HUMAN") == "1" or agent_shell() is None
        res = Service(bus, HUMAN if human else PR_AGENT).resume(args.thread, extra_rounds=args.rounds)
        t = res["thread"]
        limit = (f"follow-ups {t['follow_ups']}, limit {t['followup_limit'] or 'none (review-only)'}"
                 if t["kind"] == "review"
                 else f"max rounds {t['max_rounds']}")
        print(f"resumed {t['id']}: status {t['status']}, {limit}"
              + (f", job {res['job']['id']}" if res.get("job") else ""))
        return 0
    if args.cmd == "rex-check":
        from . import rexcheck
        if args.session or args.block:
            reports = [rexcheck.check(bus, session_id=args.session, block=args.block, agent=args.agent)]
        else:  # --agent alone narrows the latest sessions to that agent
            reports = [rexcheck.check(bus, session_id=s) for s in rexcheck.latest_sessions(bus, args.agent)]
        if args.json:
            print(json.dumps(reports, indent=2))
        else:
            print("\n".join(rexcheck.format_report(r) for r in reports) or "no sessions registered")
        return 0 if reports and all(r["ok"] for r in reports) else 1
    if args.cmd == "watch":
        t = bus.thread(args.thread)
        peers = [] if args.no_peers else [p for p in t["participants"] if p != t["initiator"]]
        print(json.dumps(rex.open_viewers(args.thread, peers)))
        return 0
    raise AssertionError(args.cmd)


if __name__ == "__main__":
    sys.exit(main())
