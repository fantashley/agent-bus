"""Operations shared by the MCP server and the CLI.

A :class:`Service` acts on behalf of one identity: an agent session (MCP) or
the human user (CLI, ``agent="human"``).  Results are plain dicts ready to serialise.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import time
from typing import Any, Callable

from . import config as cfg
from . import autoresume, changes, evidence as ev, headbuild, keep, provenance, quota, snapshot
from . import rex, unvotable, upstream, worker
from .peers import ADAPTERS
from .db import (HUMAN, PR_ACTORS, PR_AGENT, PR_RELAY, SYSTEM, Bus, BusError, deadline_message, head_build_attempt, is_quiet,
                 over_followup_limit, overdue, past_deadline, resume_call, review_progress, wrap_peer)

# A pinned commit id: the full 40 hex digits, or a prefix of at least 7 that request_review
# resolves to one commit in the repo (#73).  Upper case is accepted and lowered.
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _is_root(base: object) -> bool:
    """Whether ``base`` names the root (#295), for a review of a repository's first commit:
    "root", jj's root() id (all 40 zeros) or git's empty tree.  A shorter run of zeros is a
    prefix like any other, which a real commit may share."""
    return isinstance(base, str) and base.lower() in ("root", snapshot.ROOT_COMMIT, snapshot.EMPTY_TREE)
FULL_ID_HINT = ("get full ids with `jj log --no-graph -r <rev> -T commit_id` or `git rev-parse <rev>`, "
                "and never extend a short id by hand")
# A label for the change under review: a jj change id, a git branch name, or e.g. "PR #12".
CHANGE_RE = re.compile(r"[A-Za-z0-9#][A-Za-z0-9 ._/#:+-]{0,99}")
# The longest testing note a review request may carry (#93).
MAX_TESTING_NOTE = 4000
BLIND_NOTE = ("Round 1 is blind: other participants' views stay hidden until you post "
              "your own with send(kind=\"proposal\").")


def present(m: dict) -> dict:
    """A message as agents see it: peer text fenced, trust explicit."""
    body = m["body"]
    if m["trust"] == "peer_data" and m["sender"] != SYSTEM:
        body = wrap_peer(m["sender"], body)
    out = {"id": m["id"], "thread": m["thread_id"], "from": "human" if m["sender"] == HUMAN else m["sender"],
           "kind": m["kind"], "trust": m["trust"], "round": m["round"], "body": body,
           "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(m["created_at"]))}
    if m["recipient"]:
        out["to"] = m["recipient"]
    if m["sender"] == HUMAN and "provenance" in m:
        # Only a short marker when flagged, never the ancestry itself (#108).
        note = provenance.peer_note(m["provenance"], m.get("provenance_records", 1))
        if note:
            out["provenance"] = note
    data = {k: v for k, v in m["data"].items() if k not in ("discussion", "session", "quiet")}
    if data:
        out["data"] = data
    return out


def thread_summary(t: dict, goal: bool = True) -> dict:
    """A thread as agents see it.  ``goal=False`` leaves out the goal: replies to a thread's
    own moves (send, wait, inbox) don't repeat it, since it can be long (#74)."""
    keys = ("id", "kind", "goal", "participants", "initiator", "status", "round", "max_rounds")
    out = {k: t[k] for k in keys}
    if t["kind"] == "review":
        # A review has no round cap; it reports passes and follow-ups instead (#71).
        del out["max_rounds"]
        out.update(review_progress(t))
    if t["initiator"] not in (HUMAN, SYSTEM, None):
        # An agent wrote the goal; label it so it isn't read as an instruction.
        out["goal"] = wrap_peer(t["initiator"], t["goal"])
    elif t["initiator"] == HUMAN and "opening_provenance" in t:
        # The human's question, unless its provenance is flagged (#108): then say so.
        note = provenance.peer_note(t["opening_provenance"]["record"], t["opening_provenance"]["records"])
        if note:
            out["goal_provenance"] = note
    if not goal:
        del out["goal"]
        out.pop("goal_provenance", None)
    if t["deadline"]:
        out["deadline"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t["deadline"]))
    if t["final_proposal"]:
        out["final_proposal"] = t["final_proposal"]
    refs = t["refs"] or {}
    if t["kind"] == "review" and refs.get("review_only"):
        out["review_only"] = True
    if t["kind"] in ("review", "discussion") and refs.get("finished"):
        # A review finished without every approval (#145), a discussion without consensus (#409).
        out["finished"] = finished_summary(t)
    return out


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


def thread_times(bus: Bus, t: dict) -> dict:
    """When a listed thread started and last had activity (a message or a status change),
    in local time, and where it was started, so the human can tie it to a session."""
    out = {"created_at": _iso(t["created_at"]), "updated_at": _iso(t["updated_at"])}
    where = bus.started_in(t)
    if where:
        out["started_in"] = where
    return out


def finished_summary(t: dict) -> dict:
    """How a review's initiator (or the human) finished it without every approval (#145):
    who, why (fenced when an agent wrote it), at which head, and what was left open."""
    f = dict((t["refs"] or {})["finished"])
    if f.get("reason") and f.get("by") not in (HUMAN, None):
        f["reason"] = wrap_peer(f["by"], f["reason"])
    return f


def finished_line(f: dict) -> str:
    """One line on a finished review's open business (#145), or on a discussion closed without
    consensus (#409), for next_action and the CLI."""
    if "backing" in f:  # a discussion's record (#409): no head, no findings
        backs = "; ".join(f"{pid} backed by {', '.join(who)}" for pid, who in sorted(f["backing"].items()))
        return (f"finished by {f.get('by')} without consensus after round {f.get('round')}"
                + (f" ({backs})" if backs else ""))
    left = []
    # #393: the open findings that wait on another change, by id only: which change is the
    # reviewer's text, so it stays in its fenced verdict, out of this trusted line (codex-1).
    waits = set(f.get("waiting_on") or ())

    def ids(fids: list) -> str:
        return ", ".join(fid + (" (waiting on another change)" if fid in waits else "") for fid in fids)
    if f.get("open_findings"):
        left.append(f"blocking findings left open: {ids(f['open_findings'])}")
    if f.get("accepted_risk"):
        left.append(f"left open with the risk accepted by {f.get('by')}: {ids(f['accepted_risk'])}")
    # A count (#154); a record from before it listed each id with its head.
    earlier = f.get("earlier_unsettled") or len(f.get("earlier_open_findings") or {})
    if earlier:
        left.append(f"{earlier} blocking finding{'s' if earlier != 1 else ''} unsettled from an earlier revision")
    if f.get("pending"):
        left.append(f"not reviewed at that head: {', '.join(f['pending'])}")
    return (f"finished by {f.get('by')} at head {str(f.get('head_commit_id'))[:12]} without every approval"
            + (f"; {'; '.join(left)}" if left else ""))


def follow_owner(t: dict, pr_url: str | None) -> tuple[bool, str]:
    """Who makes the initiator's moves on a review an agent follows (#228): the human user on
    a review they started, or continue with `agent-bus pr` (#151), else the agent that
    requested it.  (Whether it is the human user, and how to name them.)"""
    by_human = t.get("initiator") == HUMAN or pr_url is not None
    return by_human, "the human user" if by_human else f"{t.get('initiator')} (the initiator)"


# Which change a finding waits on is the reviewer's text ("depends_on"): these trusted lines name
# only the ids, and point at the verdict, where it is fenced as peer data (#393, codex-1).
WAITING_WHERE = "its reviewer's verdict names which"


def waiting_note(waiting: dict | None) -> str:
    """The open blockers that wait on another change (#393), for a request for changes' line:
    `` codex-2 waits on another change (its reviewer's verdict names which): land that first.``,
    or ""."""
    if not waiting or not waiting.get("on"):
        return ""
    if len(waiting["on"]) == 1:
        return f" {waiting['on'][0]} waits on another change ({WAITING_WHERE}): land that first."
    return (f" {', '.join(waiting['on'])} wait on other changes (their reviewers' verdicts name which): "
            "land those first.")


def review_next_action(t: dict, st: dict, job: dict | None, last_failed: bool = False,
                       pushback_pending: bool = False, follower: bool = False, pr_url: str | None = None,
                       waiting: dict | None = None) -> str:
    """A one-line hint for a review's initiator (#117): keep waiting, fix, done, or stop, or,
    on a review-only review (#145), await_head: the change's author fixes it, not the initiator.
    ``st`` is the thread's review_standings, ``job`` its active job (or None),
    ``last_failed`` whether its latest review job failed with nothing running (a worker that
    died, say), and ``pushback_pending`` whether the current pass is a pushback still due
    its verdict.  ``follower``: phrased for an agent following someone else's review (#228),
    which has none of the initiator's moves: where the initiator would retry, fix or request
    the next head, it says who does (with the human user's command; ``pr_url`` when
    `agent-bus pr` maps the review), and it never offers finish_review.  ``waiting`` (#393):
    the open blockers at the head that wait on another change, ``{"on": [ids], "only": whether
    every open blocker does}`` (Service._waiting), named by id on a request for changes' line;
    with nothing else to fix, the fix is to land that change first."""
    head = st.get("head_commit_id") or ""
    review_only = bool((t.get("refs") or {}).get("review_only"))
    tid = t.get("id") or "<thread>"
    by_human, owner = follow_owner(t, pr_url)
    if job is not None and job["kind"] == "debrief":
        return "wait: debrief replies are on their way"
    if (t.get("refs") or {}).get("finished"):
        return f"done: {finished_line(t['refs']['finished'])}"
    if t["status"] == "cancelled":
        return "stop: the review was cancelled"
    offer = worker.retry_offer(t) if job is None else None
    if offer and follower:
        how = (f"tell the human user, who can run `agent-bus resume {tid}` to retry it" if by_human else
               f"{owner} may retry it once, or the human user can run `agent-bus resume {tid}`")
        return (f"stop: {offer['reviewer']}'s pass at head {head} gave no usable verdict (see the latest system "
                f"notice); {how}")
    if offer:
        # A pass that gave no usable verdict, with its one initiator retry still unused (#154).
        return (f"retry: {offer['reviewer']}'s pass at head {head} gave no usable verdict (see the latest system "
                f"notice). {worker.retry_call(t, offer['reviewer'])}; or {resume_call(tid, t.get('initiator'))}")
    if t["status"] == "needs_human":
        if follower:
            return ("stop: the thread waits for the human user; read the latest system notice and tell them "
                    "what it says (" + ("they" if by_human else f"{owner} or they") + " can resume it)")
        return ("stop: the thread is parked; read the latest system notice. If what stopped it is settled or fixed, "
                f"{resume_call(tid, t.get('initiator'))} to go on; otherwise tell the human user what the notice says")
    if st["complete"]:
        several = len(st["reviewers"]) > 1
        return f"done: {'every required reviewer' if several else next(iter(st['reviewers']))} approved head {head}"
    # A failed pass with no verdict to act on: a pushback's earlier request for changes still
    # shows, but only a resume reruns that pass.
    unreviewed = [r for r, v in st["reviewers"].items() if v["state"] in ("reviewing", "pending", "stale")]
    # A review-only pass that failed before every reviewer gave a verdict (#148) is resumable too.
    if last_failed and (pushback_pending or not st["changes_requested"] or (review_only and unreviewed)):
        how = (f"tell the human user, who can run `agent-bus resume {tid}`" if follower else
               resume_call(tid, t.get('initiator')))
        return f"stop: the last review pass failed and nothing is running; {how} to retry it"
    # A request for changes on the current head ends the pass, even while its worker is
    # still closing the job: nobody else reviews this head until there is a fix.  Past the
    # follow-up limit the worker parks the thread (or died before it could): a new request
    # would fail with REVIEW_LIMIT_REACHED.
    if st["changes_requested"] and over_followup_limit(st):
        return ("stop: the review still asks for changes after its follow-up limit (REVIEW_LIMIT_REACHED); "
                + ("tell the human user" if follower else
                   f"tell the human user, or {resume_call(tid, t.get('initiator'))} to allow more follow-ups")
                + (f", or finish_review(\"{tid}\", reason) to end it"
                   if review_only and not follower else ""))
    if st["changes_requested"] and review_only and job is not None and unreviewed:
        # Every reviewer gives a verdict on each head of a review-only review (#148).
        return (f"wait: {', '.join(st['changes_requested'])} asked for changes on head {head}; "
                f"{', '.join(unreviewed)} still to review it")
    if st["changes_requested"] and follower:
        who = ", ".join(st["changes_requested"])
        if not review_only:
            return (f"await_head: {who} asked for changes on head {head};{waiting_note(waiting)} {owner} addresses "
                    "them and requests the next head, not you: stop waiting until it does")
        nxt = (f"`agent-bus pr update {pr_url}` requests the follow-up (the human user runs it, or an agent "
               "does when they ask)" if pr_url else
               f"{owner} requests the follow-up")
        end = (f"`agent-bus pr finish {pr_url} --reason ...`" if pr_url else
               f"`agent-bus finish {tid} --reason ...`" if by_human else f"{owner} or the human user")
        return (f"await_head: {who} asked for changes on head {head}.{waiting_note(waiting)} This review is "
                f"review-only: the change's author fixes them, and when they push a new head (or reply), {nxt}. "
                f"Stop waiting until then; ending the review is up to {end}")
    if st["changes_requested"] and review_only:
        # The initiator isn't the change's author (#145): nothing for it to fix.
        return (f"await_head: {', '.join(st['changes_requested'])} asked for changes on head {head}."
                f"{waiting_note(waiting)} This review is review-only, so the change's author fixes them, not you: "
                "stop waiting. When the author pushes a new head, request_review again with it and "
                f"prev_head_commit_id={head} (send their replies as a note first); or call finish_review(\"{tid}\", reason) to end the review now." + worker.NEW_BASE_HINT)
    if st["changes_requested"] and waiting and waiting.get("on") and waiting.get("only"):
        # Nothing to fix in this head: what it waits on lands first (#393, t-5b231a).
        return (f"fix: {', '.join(st['changes_requested'])} asked for changes on head {head}, and every open "
                f"blocker ({', '.join(waiting['on'])}) waits on another change, which the verdict names. Once that "
                "has landed, merge it in (or rebase onto it), then request_review again with the new head and "
                f"prev_head_commit_id={head}; or finish_review(\"{tid}\", reason) to end the review without every "
                "approval." + worker.NEW_BASE_HINT)
    if st["changes_requested"]:
        return (f"fix: {', '.join(st['changes_requested'])} asked for changes on head {head}.{waiting_note(waiting)} "
                "Address the blocking findings, send a note on each, then request_review again with the new head and "
                f"prev_head_commit_id={head} (or send evidence and request the same head to push back; "
                f"or finish_review(\"{tid}\", reason) to end the review without every approval)." + worker.NEW_BASE_HINT)
    if job is not None:
        who = [r for r, v in st["reviewers"].items() if v["state"] == "reviewing"] or st["pending"]
        return f"wait: {', '.join(who) or 'a reviewer'} is reviewing head {head}"
    if st["pending"]:
        return f"wait: {', '.join(st['pending'])} still to review head {head}"
    return "wait"


def joins(fn: Callable) -> Callable:
    """A Service method that names a thread: the calling session joins that thread, so its
    mail reaches this session without naming it from then on (#322, Bus.join).  A named
    ``thread`` is joined first, committed before the method changes anything or launches a
    job (codex-3), so a server lost midway can't leave an action of this session's on a
    thread it isn't on; a thread the method creates or finds (a review without ``thread``)
    is joined in that transaction (a fresh thread records its starting session) or, failing
    that, once the method returns."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(self: "Service", *args: Any, **kwargs: Any) -> Any:
        named = sig.bind(self, *args, **kwargs).arguments.get("thread")
        if named:
            self._join(named)
        res = fn(self, *args, **kwargs)
        if not named and isinstance(res, dict) and isinstance(res.get("thread"), dict) and res["thread"].get("id"):
            self._join(res["thread"]["id"])
        return res
    return wrapper


class _Discover(list):
    """The remote reviewers of a review request none of whose machines was asked yet (see
    ``Service._admit_review``)."""


class _Reprobe(Exception):
    """A review request landed on a thread whose remote reviewers run with settings their
    machines weren't asked about (yet): nothing was committed; ask about ``settings``, and,
    with ``reads``, whether they take the thread's read repos and upstream files (#432)."""

    def __init__(self, settings: dict, reads: bool = False):
        super().__init__("the admission probe asked about other settings")
        self.settings, self.reads = settings, reads


class _Asked(dict):
    """The settings each remote reviewer's machine was asked about, by address; ``reads``:
    whether it was also asked if it takes read repos and upstream files."""
    reads = False


class Service:
    def __init__(self, bus: Bus, agent: str, session_id: str | None = None, config: cfg.Config | None = None):
        self.bus = bus
        self.agent = agent
        self.session_id = session_id
        self.config = config or cfg.Config.load()

    @property
    def subscriber(self) -> str:
        return self.session_id or self.agent

    def _join(self, thread: str) -> None:
        """This agent session joins ``thread`` (#322); the human's CLI and the bus never do."""
        if self.session_id and self.agent not in (HUMAN, SYSTEM):
            self.bus.join(thread, self.session_id)

    # ------------------------------------------------------------------ messaging

    @joins
    def send(self, body: str | None = None, thread: str | None = None, to: str | None = None,
             kind: str = "message", on: str | None = None, stance: str | None = None,
             reasons: str | None = None, refs: dict | None = None, caveats: str | None = None) -> dict:
        reasons = reasons.strip() if reasons and reasons.strip() else None
        caveats = caveats.strip() if caveats and caveats.strip() else None
        if caveats and (kind != "vote" or stance != "agree"):
            # Non-blocking concerns that come with an agreement (#101); an objection's
            # concerns are its reasons.
            raise BusError("BAD_VOTE", "caveats go only on an agree vote; put an objection's concerns in reasons")
        if kind == "vote":
            # A vote's on/stance/reasons say everything; a body is optional (#74).  The
            # reasons go into the body too, so every rendering of the vote shows them.
            text = body.strip() if body and body.strip() else ""
            if not text:
                body = reasons or f"{stance} on {on}"
            elif reasons and reasons not in text:
                body = f"{text}\n\nReasons: {reasons}"
            if caveats:  # shown under the vote wherever it is rendered
                body += f"\n\nCaveats (non-blocking): {caveats}"
        if not body or not body.strip():
            raise ValueError("body is empty")
        if to is not None and cfg.is_remote(to):
            # An agent on another machine (#18) has no mailbox here: it reads a discussion it is
            # on at its next turn, and nothing else.
            if thread is None or to not in self.bus.thread(thread)["participants"]:
                raise BusError("BAD_REQUEST", f"{to} is on another machine: it can be named as a peer in a "
                                              "discussion (and addressed on that thread), not messaged")
        elif to is not None:
            if not self.config.is_participant(to):
                raise ValueError(f"`to` must be one of {', '.join(self.config.participant_map())}")
            self.config.require_available(to, "recipient")
        if kind not in ("message", "proposal", "vote", "status"):
            raise ValueError("kind must be message, proposal, vote or status")
        if thread is None:
            if not to:
                raise ValueError("give `thread`, or `to` to start a new chat thread")
            t = self.bus.create_thread("chat", body.strip().splitlines()[0][:120], [self.agent, to],
                                       initiator=self.agent, initiator_session=self.session_id,
                                       max_messages=self.config.max_messages)
            thread = t["id"]
        data: dict[str, Any] = {}
        if refs:
            data["refs"] = refs
        if kind == "vote":
            data.update(on=on, stance=stance, reasons=reasons or body)
            if caveats:
                data["caveats"] = caveats
        m = self.bus.post(thread, self.agent, body, kind=kind, session_id=self.session_id, recipient=to,
                          data=data)
        t = self.bus.thread(thread)
        res = {"posted": present(m), "thread": thread_summary(t, goal=False)}
        if kind == "vote" and t["status"] == "open" and not self.bus._blind(t, self.agent):
            note = self._superseded(thread, on)
            if note:
                res["superseded"] = note
        if t["kind"] == "discussion" and t["status"] == "open":
            res["next"] = "Call wait(thread) for the other participants' moves."
        return res

    def _superseded(self, thread: str, on: str) -> str | None:
        """A warning when a vote went to a proposal that newer ones have since followed:
        proposals arrive concurrently, so one may land just before a vote on an older one."""
        props = self.bus.proposals(thread)
        target = next((p for p in props if p["data"].get("proposal_id") == on), None)
        newer = [p for p in props if target and p["id"] > target["id"]]
        if not newer:
            return None
        return (f"{on} is not the latest proposal: {self._list_proposals(newer)} came after it. Your vote "
                "counts only for " + on + "; vote on a newer one if that is what you back.")

    @staticmethod
    def _list_proposals(props: list[dict]) -> str:
        return ", ".join(f"{p['data']['proposal_id']} (by {p['sender']})" for p in props)

    def _newer_than_my_stance(self, t: dict) -> str | None:
        """A hint for a participant whose latest vote predates proposals from others: they
        may want to vote on the newer one (proposals and votes cross in flight)."""
        if t["kind"] != "discussion" or t["status"] != "open" or self.agent not in t["participants"]:
            return None
        mine = self.bus.standings(t["id"]).get(self.agent)
        if not mine:
            return None
        newer = [p for p in self.bus.proposals(t["id"])
                 if p["id"] > mine["message_id"] and p["sender"] != self.agent]
        if not newer:
            return None
        return (f"Proposals posted since your latest stance ({mine['stance']} on {mine['proposal_id']}): "
                f"{self._list_proposals(newer)}. Your stance still counts only for {mine['proposal_id']}.")

    def reply(self, message_id: int, body: str) -> dict:
        orig = self.bus.message(message_id)
        sender = orig["sender"]
        if sender not in (HUMAN, SYSTEM, self.agent) and not self.config.is_peer(sender):
            # A participant since removed from the config: a reply to it must not become a
            # message to the whole thread.
            raise ValueError(f"can't reply to {sender}: it is no longer a configured participant")
        to = sender if sender not in (HUMAN, SYSTEM, self.agent) else None
        return self.send(body, thread=orig["thread_id"], to=to)

    def _present_all(self, msgs: list[dict]) -> list[dict]:
        """``msgs`` (from one thread) as present() shows them, with a note on each bus notice
        on a review this agent follows (#228): the notice is written for whoever makes the
        initiator's moves, so its calls (request_review, finish_review, pushing a commit)
        aren't the reader's.  Only where next_action comes with them: wait, inbox(thread),
        history."""
        owners: dict[str, str | None] = {}
        out = []
        for m in msgs:
            p = present(m)
            if m["sender"] == SYSTEM and not is_quiet(m):
                tid = m["thread_id"]
                if tid not in owners:
                    t = self.bus.thread(tid)
                    following, url = self._following(t)
                    owners[tid] = follow_owner(t, url)[1] if following else None
                if owners[tid]:
                    p["note"] = (f"Written for {owners[tid]}, not you: you follow this review, so leave the calls "
                                 "it names to them. next_action says what is yours to do.")
            out.append(p)
        return out

    @joins
    def inbox(self, thread: str | None = None, limit: int = 50) -> dict:
        msgs = self.bus.unread(self.subscriber, self.agent, thread_id=thread, limit=max(1, min(limit, 200)))
        return self._batch(thread, msgs)

    def _batch(self, thread: str | None, msgs: list[dict]) -> dict:
        res: dict[str, Any] = {"messages": self._present_all(msgs) if thread else [present(m) for m in msgs]}
        if thread:
            t = self.bus.thread(thread)
            res["thread"] = thread_summary(t, goal=False)
            if t["kind"] == "review":
                res.update(self.review_state(t))  # every wake-up says where the review stands (#117)
            # The last message in this batch (or, with none, the last one read on the
            # thread): pass it to wait(after_message_id=...) to replay anything after it,
            # e.g. a reply lost when the connection dropped, or the next page (#72).
            res["cursor"] = msgs[-1]["id"] if msgs else self.bus.cursor(self.subscriber, thread, self.agent)
            if self.bus._blind(t, self.agent):
                res["blind"] = BLIND_NOTE
            else:
                hint = self._newer_than_my_stance(t)
                if hint:
                    res["newer_proposals"] = hint
        return res

    # ------------------------------------------------------------------ waiting (#72)

    @joins
    def poll(self, thread: str, after_message_id: int | None = None, limit: int = 50,
             wake_quiet: bool = False) -> dict | None:
        """One look for ``wait``: the unread messages on ``thread``, marked read, when they
        should end the wait; otherwise None, leaving them unread.  Routine lifecycle
        notices (db.is_quiet) don't end it by themselves unless ``wake_quiet``; a full
        page does, so quiet notices can never hide what comes after them.
        ``after_message_id`` replays everything after that message instead (Bus.replay)."""
        self.bus.expire_discussion(thread)  # its notice is then among the messages (#74)
        if after_message_id is not None:
            msgs = self.bus.replay(self.subscriber, self.agent, thread, int(after_message_id), limit=limit)
            return self._batch(thread, msgs) if msgs else None
        msgs = self.bus.unread(self.subscriber, self.agent, thread_id=thread, limit=limit, advance=False)
        if not msgs or (not wake_quiet and len(msgs) < limit and all(is_quiet(m) for m in msgs)):
            return None
        self.bus.mark_read_msgs(self.subscriber, self.bus.thread(thread), self.agent, msgs)
        return self._batch(thread, msgs)

    @joins
    def wait_timeout(self, thread: str, deliver: bool = True) -> dict:
        """What ``wait`` returns when nothing woke it: any quiet notices still unread, the
        thread's state and the progress of its current job.  ``deliver=False`` leaves
        unread messages for a concurrent wait that is still running."""
        delivered = self.poll(thread, wake_quiet=True) if deliver else None
        res: dict[str, Any] = {"status": "timeout", **self.thread_state(thread)}
        res["thread"].pop("goal", None)  # the caller has it already; it can be long
        res["thread"].pop("goal_provenance", None)  # and its marker with it
        if delivered:
            res["messages"] = delivered["messages"]
        res["cursor"] = delivered["cursor"] if delivered else self.bus.cursor(self.subscriber, thread, self.agent)
        progress = self.progress(thread)
        if progress:
            res["progress"] = progress
            waiting = [p for p, v in progress["peers"].items() if v["state"] == "waiting_for_head_build"]
            if waiting and str(res.get("next_action", "")).startswith("wait:"):
                # Not yet reviewing (#265): its pass starts once the head's own build is done.
                res["next_action"] = (f"wait: {', '.join(waiting)} reviews head {progress['head_build']['head']} "
                                      "once its own build is done (building now)")
        return res

    def settled(self, thread: str) -> bool:
        """Whether nothing can arrive on ``thread`` for ``wait`` (#208): no job queued or
        running on it (a debrief's included), and it is closed, or a review waiting for the
        author's next head (next_action fix: or await_head:)."""
        if self.bus.active_job(thread):
            return False
        t = self.bus.thread(thread)
        if t["status"] in ("resolved", "cancelled"):
            return True
        return t["kind"] == "review" and t["status"] == "open" and \
            self.review_state(t, as_initiator=True)["next_action"].startswith(("fix:", "await_head:"))

    def may_settle(self, thread: str) -> bool:
        """A cheap read for ``wait``'s poller before settled_wait's write transaction: no
        live job on the thread (an expired lease's goes on to be reaped there), and the
        thread is closed or an open review."""
        if self.bus.has_live_job(thread):
            return False
        t = self.bus.thread(thread)
        return t["status"] in ("resolved", "cancelled") or (t["kind"] == "review" and t["status"] == "open")

    def settled_wait(self, thread: str) -> dict | None:
        """What ``wait`` returns at once when the thread is settled (#208): its unread mail,
        else what the timeout would give; None while something can still arrive.  One write
        transaction, so no job (a debrief, say) is queued between the check and the result."""
        with self.bus.tx():
            if not self.settled(thread):
                return None
            return self.poll(thread) or self.wait_timeout(thread)

    def progress(self, thread: str) -> dict | None:
        """How the thread's latest job is going, from its progress events: per peer that
        has taken a turn in it, the turn's state, elapsed time, latest activity and counts,
        and while it works, the time its turn has left.
        Metadata only: event text can be a peer's draft, which the caller must not see
        before it is posted (and never unfenced).  The one exception (#289): on a review, a
        peer's latest one-line progress note, fenced as its peer_data (a worker records notes
        on reviews only, never on a discussion's blind round)."""
        jobs = self.bus.jobs(thread)
        if not jobs:
            return None
        job = jobs[-1]
        now = time.time()
        # Not the job's error: it can quote what a peer was about to post.
        info: dict[str, Any] = {"status": job["status"], "elapsed_s": round(now - job["created_at"])}
        turns: dict[str, dict] = {}
        events = self.bus.events(thread, job_id=job["id"])
        for e in events:
            agent, kind = e["agent"], e["kind"]
            if not agent:
                continue
            if kind == "turn_start":
                turns[agent] = {"state": "working", "start": e["created_at"], "end": None, "last": e,
                                "tool_calls": 0, "failed_tool_calls": 0, "api_retries": 0, "errors": 0,
                                "limit": None, "limit_at": None, "note": None}
                continue
            turn = turns.get(agent)
            if turn is None:
                continue
            # Bookkeeping, for a later debrief or turn (``Worker.note_profile``, ``Worker.note_given``).
            if kind in ("profile", "given"):
                continue
            if kind == "turn_limit":
                # Bookkeeping, not activity: the CLI starts right after it (a fresh-session
                # fallback's run sets a new limit from its own start).
                m = re.match(r"(\d+) s$", e["text"] or "")
                if m:
                    turn["limit"], turn["limit_at"] = int(m.group(1)), e["created_at"]
                continue
            if kind == "progress_note":
                turn["note"] = e
            turn["last"] = e
            if kind == "turn_end":
                turn["state"] = "failed" if (e["text"] or "").startswith("failed") else "done"
                turn["end"] = e["created_at"]
            elif kind == "tool":
                turn["tool_calls"] += 1
            elif kind == "tool_failed":
                turn["failed_tool_calls"] += 1
            elif kind == "api_retry":
                turn["api_retries"] += 1
            elif kind == "error":
                turn["errors"] += 1
        peers: dict[str, dict] = {}
        review = self.bus.thread(thread)["kind"] == "review"
        for agent, turn in turns.items():
            state = turn["state"]
            if state == "working" and job["status"] not in ("queued", "running"):
                state = "stopped"  # its worker ended mid-turn
            out = {"state": state, "turn_elapsed_s": round((turn["end"] or now) - turn["start"]),
                   "last_event": turn["last"]["kind"], "last_event_age_s": round(now - turn["last"]["created_at"]),
                   "tool_calls": turn["tool_calls"]}
            out.update({k: turn[k] for k in ("failed_tool_calls", "api_retries", "errors") if turn[k]})
            if state == "working" and turn["limit"] is not None:
                out["time_left_s"] = max(0, round(turn["limit_at"] + turn["limit"] - now))
            note = turn["note"]
            if note is not None and note["text"] and review:
                out["note"] = wrap_peer(agent, note["text"])
                out["note_age_s"] = round(now - note["created_at"])
            peers[agent] = out
        res: dict[str, Any] = {"job": info, "peers": peers}
        build = head_build_attempt(events, job.get("lease_owner"))
        if build:
            # The head's nix build (#188): while it runs, no peer has a turn to show.  An
            # attempt by a worker that no longer holds the job stopped with it (#198).
            end = build["end"]
            state = "done" if end else "building" if job["status"] in ("queued", "running") and \
                build["owner"] in (None, job.get("lease_owner")) else "stopped"
            res["head_build"] = {"head": build["head"][:12], "state": state,
                                 "elapsed_s": round((end or now) - build["start"])}
            # The reviewer the build is for, which has no turn yet (#265: it showed as peers: {}).
            # As Worker.first_pass picks it: the current one, or once that one has a verdict on
            # this head (its worker died before the handoff), the one it hands the head to (codex-3).
            refs = self.bus.thread(thread)["refs"] or {}
            reviewer = refs.get("reviewer")
            if state == "building" and job["kind"] == "review" and reviewer:
                st = (self.bus.review_standings(thread)["reviewers"].get(reviewer) or {}).get("state")
                if refs.get("reviewers") and st in ("approved", "changes_requested"):
                    reviewer = worker.handoff(self.bus, thread, reviewer, st, bool(refs.get("review_only")))
                elif st not in ("reviewing", "pending", "stale"):
                    reviewer = None
                if reviewer and reviewer not in peers:
                    peers[reviewer] = {"state": "waiting_for_head_build"}
        return res

    @joins
    def history(self, thread: str, limit: int = 200) -> dict:
        self.bus.expire_discussion(thread)
        h = self.bus.history(thread, viewer=None if self.agent == HUMAN else self.agent, limit=limit)
        res = {"thread": thread_summary(h["thread"]), "messages": self._present_all(h["messages"])}
        if ev.of(h["thread"]):
            res["evidence"] = ev.present(h["thread"])
        if h["thread"]["kind"] == "review":
            res.update(self.review_state(h["thread"]))
        if h["blind"]:
            res["blind"] = "Round 1 is blind until you post your own proposal."
        return res

    def threads(self, include_closed: bool = False) -> dict:
        who = None if self.agent == HUMAN else self.agent
        self.bus.expire_discussions()
        # An agent's session lists the threads whose mail it gets (#322); the human sees all.
        session = self.session_id if who else None
        return {"threads": [{**thread_summary(t), **thread_times(self.bus, t)}
                            for t in self.bus.threads(include_closed, agent_type=who, session=session)]}

    def thread_state(self, thread: str) -> dict:
        self.bus.expire_discussion(thread)
        t = self.bus.thread(thread)
        res: dict[str, Any] = {"thread": thread_summary(t)}
        if t["kind"] == "discussion":
            if self.bus._blind(t, self.agent):
                res["blind"] = BLIND_NOTE  # standings would show who has proposed what
            else:
                res["standings"] = self.bus.standings(thread)
                hint = self._newer_than_my_stance(t)
                if hint:
                    res["newer_proposals"] = hint
            job = self.bus.active_job(thread)
            res["worker"] = job["status"] if job else "idle"
        elif t["kind"] == "review":
            res.update(self.review_state(t))
        return res

    def review_state(self, t: dict, as_initiator: bool = False) -> dict:
        """A review thread's standings and what its initiator should do next (#117), or, for
        an agent following someone else's review, what happens next (#228)."""
        job = self.bus.active_job(t["id"])  # reaps first: a dead worker's reviewer is no longer "reviewing"
        st = self.bus.review_standings(t["id"])
        jobs = [j for j in self.bus.jobs(t["id"]) if j["kind"] != "debrief"] if job is None else []
        failed = t["status"] == "open" and bool(jobs) and jobs[-1]["status"] == "failed"
        follower, url = (False, None) if as_initiator else self._following(t)
        return {"review": st, "next_action": review_next_action(
            t, st, job, failed, failed and self._pushback_pending(t), follower=follower, pr_url=url,
            waiting=self._waiting(t, st))}

    def _waiting(self, t: dict, st: dict) -> dict | None:
        """The open blockers at the head that wait on another change (#393): ``{"on": [ids],
        "only": whether every open blocker there does}``, from the last verdict of each reviewer
        asking for changes; None when none does.  Ids only: which change is the reviewer's text."""
        on, blocking = [], 0
        for r in st.get("changes_requested") or []:
            v = self.bus.last_verdict(t["id"], r)
            for f in (v["data"].get("findings") or []) if v else []:
                if isinstance(f, dict) and f.get("id") and worker.blocks(f):
                    blocking += 1
                    if isinstance(f.get("depends_on"), str) and f["depends_on"]:
                        on.append(f["id"])
        return {"on": on, "only": len(on) == blocking} if on else None

    def _following(self, t: dict) -> tuple[bool, str | None]:
        """Whether this agent follows review ``t`` (#228), and the pull request it maps to.
        An agent that isn't its initiator follows it; on a review `agent-bus pr` maps (#151),
        which the human user drives with the PR commands, every agent does, its initiator
        included (a review the v1 skill started, imported or adopted)."""
        if t["kind"] != "review" or self.agent in (HUMAN, SYSTEM):
            return False, None
        url = self._pr_url(t)
        return url is not None or self.bus.follows(t, self.agent), url

    def _pr_url(self, t: dict) -> str | None:
        """The pull request `agent-bus pr` maps a review-only review to (#151), if any."""
        if not (t["refs"] or {}).get("review_only") or not self.bus._has_table("pr_reviews"):
            return None
        r = self.bus._one("SELECT host, repo, pr FROM pr_reviews WHERE thread_id=?", t["id"])
        return f"https://{r['host']}/{r['repo']}/pull/{r['pr']}" if r else None

    # ------------------------------------------------------------- coordination

    def _quota_block(self, agent: str, override: dict | None = None) -> dict | None:
        return quota.block_for(self.bus, self.config, agent, self.config.peer_settings(agent, override))

    def _quota_check(self, agent: str, role: str, override: dict | None = None) -> None:
        """Fail fast, before any job is queued, when ``agent`` is known to be out of usage."""
        block = self._quota_block(agent, override)
        if block:
            raise BusError(quota.code(block), quota.message(agent, role, block, self.config))

    def _isolation_refusal(self, agent: str, repo: str | None, read: list[dict] | None, kind: str) -> str | None:
        """Why the isolation gate (#32, t-b8903b) would refuse ``agent``'s turns on a new thread of
        ``kind`` in ``repo``, or None: the worker's gate decides each turn; this only fails fast,
        so only when every mode the thread's turns could run in is refused.  A review in a repo
        with ``peer_commands`` may run commands, or fall back to read-only turns (a sparse
        snapshot, no free read slot: codex-8 on #331)."""
        from . import isolation
        from .peers import ADAPTERS, adapter
        from .worker import usable_review_dirs
        if cfg.is_remote(agent):
            return None  # its own machine's gate and evidence decide (#18): ``_admit_remote`` asks it
        if self.config.harness_of(agent) not in isolation.GATED:
            return None
        ad = adapter(agent, self.config, repo=repo, read_repos=[r["repo"] for r in read or []])
        where = repo or "/"
        # A review's turns run in a snapshot or copy of the pinned head, whose project config the
        # worker's gate reads; the live checkout's isn't theirs, so it isn't judged here (codex-2).
        cwd = "/" if kind == "review" else where
        errors = [isolation.gate(self.bus, self.config, ad, "read-only", where, cwd)["error"]]
        if kind == "review" and repo and ADAPTERS[self.config.harness_of(agent)].runs_commands \
                and self.config.peer_commands(repo) and not ad.commands_unavailable():
            dirs = usable_review_dirs(self.config, repo)[0]
            # A worker launches a review's commands turn from the checkout, its PATH anchored there
            # (``Worker.run_cli``): so is the launch described here (codex-8 on PR #347).
            ad.launch_dir = repo
            errors.insert(0, isolation.gate_pages(self.bus, self.config, ad, "commands", where, cwd,
                                                  ad.commands_path(dirs), dirs)[0]["error"])
        return errors[0] if all(errors) else None

    def _remote_only_discussions(self, names: list, what: str) -> None:
        """REMOTE_REPO_UNSUPPORTED (#18, stage 1) when ``names`` has an agent on another machine:
        those take part only in discussions without files.  Nothing is shipped to them, and
        nothing is read from a checkout of theirs that might be on another commit."""
        there = [n for n in names if cfg.is_remote(n)]
        if there:
            raise BusError("REMOTE_REPO_UNSUPPORTED",
                           f"{', '.join(there)} {'is' if len(there) == 1 else 'are'} on another machine, and "
                           f"{what}: agents on other machines take part only in discussions without a repo, "
                           "read repos or upstream files. Use this machine's agents, or leave the files out and "
                           "paste what the peers need as evidence.")

    def _remote_review_search(self, names: list, repo_path: str, read: list[dict] | None = None) -> None:
        """REMOTE_REPO_UNSUPPORTED when a review of a repository whose config turns web search
        off, or one with such a read repo (``read``, #432), names a reviewer on another machine
        (codex-2 on #383).  That setting keeps every agent's queries about the repository off the
        web; the other machine launches its CLI with its own settings, and nothing in the
        protocol yet makes it hold to this one."""
        there = [n for n in names if n and cfg.is_remote(n)]
        off = next((r for r in (repo_path, *(x["repo"] for x in read or [])) if not self.config.repo_web_search(r)),
                   None)
        if there and off:
            which = "this repository's config" if off == repo_path else f"the config of its read repo {off}"
            raise BusError("REMOTE_REPO_UNSUPPORTED",
                           f"{', '.join(there)} {'is' if len(there) == 1 else 'are'} on another machine, and "
                           f"{which} turns web search off (`web_search: false`), which agent-bus can't "
                           "enforce there. Use this machine's agents"
                           + ("." if off == repo_path else ", or leave that read repo out."))

    def _admit_review(self, names: list[str]) -> dict | None:
        """The admission probe for a review request's reviewers on other machines, made before
        its transaction, about the settings each one's pass will run with (codex-7 on #383).
        Those are the ones the thread the request lands on keeps, merged with the request's,
        and which thread that is (a follow-up's, a repeat's, one whose dead worker's pass is
        retried) is only decided in the transaction.  So the first attempt of a request asks
        nothing: it returns a ``_Discover``, on which ``_check_admitted`` ends the transaction
        with nothing committed and reports the settings.  The next attempt (``request_review``
        makes it) asks about exactly those, and returns what it asked.  None when no reviewer
        is remote."""
        there = [n for n in names if cfg.is_remote(n)]
        if not there:
            return None
        known = getattr(self, "_reprobe", None)
        if known is None:
            return _Discover(there)
        asked = _Asked({a: dict(known.settings.get(a) or {}) for a in there})
        asked.reads = known.reads
        self._admit_remote(there, asked, review=True, reads=known.reads)
        return asked

    def _check_admitted(self, probed: dict | None, tid: str | None) -> None:
        """Last in the transaction that commits a review request, whichever thread it landed
        on and by whichever path: the settings each remote reviewer's pass will run with there
        must be the ones its machine was asked about, and so must whether the thread has read
        repos or upstream files, which only its stored refs say on a follow-up (#432).  If none
        was asked yet, or they differ, ``_Reprobe``: nothing is committed (no job, no retry
        spent), and the request is made again asking about them."""
        if probed is None or tid is None:
            return  # no remote reviewer; or no such thread, which the caller refuses next
        refs = self.bus.thread(tid)["refs"] or {}
        if refs.get("repo"):
            self._remote_review_search(list(probed), refs["repo"], refs.get("read_repos"))
        kept, reads = refs.get("peer_settings") or {}, bool(refs.get("read_repos") or refs.get("upstream_sources"))
        actual = {a: dict(kept.get(a) or {}) for a in probed}
        if isinstance(probed, _Discover) or actual != probed or reads != probed.reads:
            raise _Reprobe(actual, reads)

    def _admit_remote(self, addresses: list[str], overrides: dict | None = None, review: bool = False,
                      reads: bool = False) -> None:
        """The admission probe (#18): ask the machine of each ``agent@host`` in ``addresses``
        whether it can take a turn, before anything is created or queued; never inside a
        transaction.  Fails with HOST_UNREACHABLE, REMOTE_VERSION_MISMATCH, AGENT_UNAVAILABLE,
        ISOLATION_UNVERIFIED or USAGE_EXHAUSTED.  A harness with no live isolation check can't
        take remote turns at all, which needs no network to say.  ``review``: the machine must
        also take reviews (stage 2); one whose agent-bus is from before them is a
        REMOTE_VERSION_MISMATCH, and is sent nothing of the change; and with ``reads``, one from
        before read repos and upstream files crossed (#432)."""
        from . import isolation, remote
        there = [a for a in addresses if cfg.is_remote(a)]
        for a in there:
            harness = self.config.harness_of(a)
            if harness not in isolation.REMOTE_HARNESSES:
                raise BusError("ISOLATION_UNVERIFIED",
                               f"{a} runs on {harness}, which has no live isolation check yet, so it can't take "
                               f"turns for another machine (only {', '.join(sorted(isolation.REMOTE_HARNESSES))} can)")
        if there:
            # With the model and effort each would run with (``overrides``: the thread's
            # peer_settings), so a limit on one model is asked about for that model.
            remote.admit(self.config, there, settings={
                a: self.config.check_settings(a, (overrides or {}).get(a)) for a in there},
                need=((remote.REVIEW,) if review else ()) + ((remote.REVIEW_READS,) if reads else ()))

    def _isolation_check(self, agent: str, repo: str | None, read: list[dict] | None, kind: str) -> None:
        why = self._isolation_refusal(agent, repo, read, kind)
        if why:
            raise BusError("ISOLATION_UNVERIFIED", why.removeprefix("ISOLATION_UNVERIFIED: "))

    def _own_agent_hint(self, name: str) -> str:
        """What to do instead when a request names the caller itself, perhaps with another model
        (#475); empty for any other name.  A thread tells its participants apart by name alone
        (mail, verdicts, debriefs, SELF_REVIEW), so a second model needs a second name."""
        if name != self.agent or not self.config.is_participant(name):
            return ""
        harness = self.config.harness_of(name)
        others = [a for a in self.config.available_agents() if a != name and self.config.harness_of(a) == harness]
        hint = f". {name} is you, whatever model is set for it; another model on your harness needs its own name: "
        if others:
            models = ((a, self.config.peer_settings(a).get("model")) for a in others)
            return hint + "use " + " or ".join(f"{a!r} ({m or 'default model'})" for a, m in models)
        return hint + ("the user can add a named participant to agent-bus's config, e.g. \"participants\": "
                       f'{{"{harness}-2": {{"harness": "{harness}", "model": "..."}}}} '
                       "(README, Named participants)")

    def start_discussion(self, question: str, peers: list[str] | None = None, repo: str | None = None,
                         context_refs: list[str] | None = None, max_rounds: int | None = None,
                         deadline_minutes: int | None = None, watch: bool = False,
                         peer_settings: dict | None = None, evidence: list | None = None,
                         read_repos: list | None = None, upstream_sources: list | None = None) -> dict:
        """``peer_settings``: optional per-peer model/effort for this discussion's headless
        turns, e.g. {"codex": {"effort": "high"}}, on top of the config's.

        ``evidence``: read-only {"title", "text"} items every peer gets with the question (#114).

        ``read_repos``: other allow-listed repositories the peers may read, as read-only copies
        of one commit each (#118; see _read_repos).

        ``upstream_sources``: third-party files at a pinned commit that agent-bus fetches for
        the peers to read (#300; see _upstream)."""
        if not question or not question.strip():
            raise ValueError("question is empty")
        evidence = ev.check(evidence)
        defaulted = peers is None
        if defaulted:
            # This machine's agents only: one on another machine joins when it is named (#18), so
            # a laptop that is asleep never stalls a discussion.
            peers = [a for a in self.config.default_agents() if a != self.agent]
        for p in peers:
            self.config.peer(p, "peer")  # unknown names (and unconfigured hosts) fail here
            if p == self.agent:
                raise ValueError("you are already a participant; list only the other agents as peers"
                                 + self._own_agent_hint(p))
            self.config.require_available(p, "peer")
        if len(set(peers)) != len(peers):
            raise ValueError("a peer is listed twice")
        if repo or read_repos or upstream_sources:
            self._remote_only_discussions(peers, "this discussion has a repo, read repos or upstream files")
        settings = {}
        for agent, value in (peer_settings or {}).items():
            if agent not in peers:
                raise ValueError(f"peer_settings names {agent!r}, which isn't a peer in this discussion")
            settings[agent] = self.config.check_settings(agent, value)
        # Out of usage: left out of a default roster (and reported), refused when named.
        skipped: dict[str, dict] = {}
        for p in list(peers):
            block = self._quota_block(p, settings.get(p))
            if block and defaulted:
                skipped[p] = block
                peers.remove(p)
                settings.pop(p, None)
            elif block:
                raise BusError(quota.code(block), quota.message(p, "peer", block, self.config))
        if not peers:
            if skipped:
                codes = {quota.code(b) for b in skipped.values()}
                raise BusError(next(iter(codes)) if len(codes) == 1 else "PEERS_CANNOT_VOTE",
                               ("no peer has usage left: " if codes == {"USAGE_EXHAUSTED"}
                                else "no peer can take a turn: ")
                               + " ".join(quota.message(p, "peer", b, self.config) for p, b in skipped.items()))
            if defaulted:
                which = "no agent" if self.agent == HUMAN else "no other agent"
                raise ValueError(f"a discussion needs at least one peer ({which} is available on this machine"
                                 + (" without being named" if set(self.config.available_agents()) - {self.agent} else "")
                                 + ")")
            raise ValueError("a discussion needs at least one peer")
        repo_path = self._allowed_repo(repo) if repo else None
        read = self._read_repos(read_repos, repo_path)
        # Isolation not shown for this launch (#32, t-b8903b): left out of a default roster (and
        # reported), refused when named.
        unverified: dict[str, str] = {}
        for p in list(peers):
            why = self._isolation_refusal(p, repo_path, read, "discussion")
            if why and defaulted:
                unverified[p] = why
                peers.remove(p)
                settings.pop(p, None)
            elif why:
                raise BusError("ISOLATION_UNVERIFIED", why.removeprefix("ISOLATION_UNVERIFIED: "))
        if not peers:
            raise BusError("ISOLATION_UNVERIFIED", "no peer can take a turn: " + " ".join(
                w.removeprefix("ISOLATION_UNVERIFIED: ") for w in unverified.values()))
        upstream_files = self._upstream(upstream_sources, repo_path, read)
        self._admit_remote(peers, settings)  # last of the checks (it uses the network), before anything exists
        rounds = max(1, min(int(max_rounds or self.config.max_rounds), 10))
        minutes = max(1, min(int(deadline_minutes or self.config.deadline_minutes), 240))
        participants = list(peers) if self.agent == HUMAN else [self.agent, *peers]
        # The thread and its opening question in one transaction, so nothing else is ever
        # posted before the question (Bus.thread looks its provenance up, #108).
        with self.bus.tx():
            t = self.bus.create_thread(
                "discussion", question.strip(), participants, initiator=self.agent,
                initiator_session=self.session_id, max_rounds=rounds,
                max_messages=max(self.config.max_messages, rounds * len(participants) * 3),
                deadline=time.time() + minutes * 60, repo=repo_path,
                refs={k: v for k, v in (("context_refs", context_refs), ("peer_settings", settings),
                                         ("evidence", evidence), ("read_repos", read),
                                         ("upstream_sources", upstream_files)) if v} or None)
            if self.agent == HUMAN:
                self.bus.post(t["id"], HUMAN, question.strip())
            else:
                # The question is the initiator's own text: it stays peer_data, never system.
                self.bus.post(t["id"], self.agent, question.strip(), session_id=self.session_id)
        self.bus.post(t["id"], SYSTEM, f"Discussion started by {'the human user' if self.agent == HUMAN else self.agent} "
                      f"with {', '.join(participants)}; up to {rounds} rounds."
                      + "".join(f" Left out: {quota.message(p, 'peer', b, self.config)}" for p, b in skipped.items())
                      + "".join(f" Left out: {w}" for w in unverified.values()),
                      kind="status", data={"quiet": True})
        job = self._dispatch(t["id"], "discussion", {"mode": "start"}, f"{t['id']}:start")
        res: dict[str, Any] = {"thread": thread_summary(self.bus.thread(t["id"])), "job": job}
        if skipped or unverified:
            res["skipped_peers"] = {**{p: quota.summary(b) for p, b in skipped.items()},
                                    **{p: {"reason": "isolation_unverified", "message": w} for p, w in unverified.items()}}
        if self.agent != HUMAN:
            res["next"] = ("Round 1 is blind. Post your own initial view now with "
                           f"send(thread=\"{t['id']}\", kind=\"proposal\", body=...) before reading anything, "
                           "then loop wait(thread) and vote or revise until the thread is resolved or "
                           "needs_human. If your turn has to end, the outcome will be in your inbox.")
        if watch:
            # An agent's viewers go next to its own recorded block, not wherever its MCP
            # server's environment points (under Codex's shared daemon that's another window).
            sess = self.bus.session(self.session_id) if self.session_id else None
            res["watch"] = rex.open_viewers(t["id"], peers, location=sess)
        return res

    @joins
    def advance_discussion(self, thread: str) -> dict:
        t = self.bus.thread(thread)
        if t["kind"] != "discussion":
            raise ValueError(f"{thread} is not a discussion")
        if self.agent not in (t["initiator"], HUMAN):
            raise BusError("NOT_INITIATOR", "only the initiator (or the human user) can advance a discussion")
        expired = self.bus.expire_discussion(thread)
        t = self.bus.thread(thread)
        if expired or past_deadline(t):
            raise BusError("DEADLINE_REACHED", deadline_message(t, parked=expired, refused="can't be advanced"))
        if t["status"] != "open":
            raise BusError("THREAD_CLOSED", f"thread is {t['status']}")
        if t["round"] >= t["max_rounds"]:
            raise BusError("THREAD_LIMIT_REACHED",
                           f"all {t['max_rounds']} rounds are used; {resume_call(thread, self.agent)} "
                           "to allow more")
        for p in t["participants"]:
            if p != t["initiator"]:
                self.config.require_available(p, "peer")
        # Peers that can't vote again (out of usage, format drift) keep their recorded
        # votes; refuse only when another round can't help.
        s = unvotable.assess(self.bus, self.config, t)
        if s.stalemate:
            raise BusError(unvotable.code(s.stuck), "no consensus is possible until these peers can vote again: "
                           + unvotable.explain(s.stuck, thread, self.config, self.agent))
        if s.everyone:
            # No headless peer can move, so a round would only be spent (issue #39); the
            # initiator can still settle it by voting on the proposal they all back.
            how = (f"{t['initiator']} (initiator) can settle it by voting on it" if self.agent == HUMAN else
                   f"vote on it with send(thread=\"{thread}\", kind=\"vote\", on=\"{s.backs}\", "
                   "stance=\"agree\"|\"object\")")
            raise BusError(unvotable.code(s.stuck), "no peer can take another round: "
                           + unvotable.explain(s.stuck, thread, self.config, self.agent)
                           + f" Every peer backs {s.backs}: {how}, or retry once they can vote again.")
        # The machines of the peers that would take the round (#18), asked before it is queued.
        self._admit_remote([p for p in t["participants"] if p != t["initiator"] and p not in s.stuck],
                           (t["refs"] or {}).get("peer_settings"))
        # Checked again where the job is queued: a sweep may have parked the thread meanwhile.
        self._launch_later = []
        try:
            with self.bus.tx():
                now = self.bus.thread(thread)
                if past_deadline(now):
                    raise BusError("DEADLINE_REACHED", deadline_message(now, parked=False,
                                                                        refused="can't be advanced"))
                if now["status"] != "open" or now["round"] != t["round"]:
                    raise BusError("THREAD_CLOSED" if now["status"] != "open" else "THREAD_BUSY",
                                   f"thread {thread} changed meanwhile ({now['status']}, round {now['round']})")
                job = self._dispatch(thread, "discussion", {"mode": "advance"}, f"{thread}:advance:{t['round'] + 1}")
            launches = self._launch_later
        finally:
            self._launch_later = None
        for j in launches:
            if j["created"]:
                worker.launch(self.bus, j["id"])
        return {"thread": thread_summary(t, goal=False), "job": job}

    @joins
    def request_review(self, reviewer: str | None, repo: str, base_commit_id: str, head_commit_id: str,
                       change_id: str | None = None, prev_head_commit_id: str | None = None,
                       focus: str | None = None, model: str | None = None, effort: str | None = None,
                       reviewers: list[str] | None = None, peer_settings: dict | None = None,
                       thread: str | None = None, testing: str | None = None,
                       evidence: list | None = None, review_only: bool | None = None,
                       read_repos: list | None = None, upstream_sources: list | None = None,
                       change_thread: str | None = None) -> dict:
        """See ``_request_review``.  With a reviewer on another machine, the request is made
        at least twice (``_admit_review``): once to find, with nothing committed, the settings
        its pass will run with on the thread the request lands on; then, after its machine
        was asked about exactly those, for real.  Every refusal of the request itself so comes
        before any machine is asked.  Settings that changed in between are asked about again
        (twice at most)."""
        self._reprobe = None
        try:
            for _ in range(4):
                try:
                    return self._request_review(
                        reviewer, repo, base_commit_id, head_commit_id, change_id, prev_head_commit_id, focus,
                        model, effort, reviewers, peer_settings, thread, testing, evidence, review_only,
                        read_repos, upstream_sources, change_thread)
                except _Reprobe as e:
                    self._reprobe = e
            raise BusError("REVIEW_BUSY", "the review's settings kept changing while its reviewer's machine was "
                                          "being asked; request again")
        finally:
            self._reprobe = None

    def _request_review(self, reviewer: str | None, repo: str, base_commit_id: str, head_commit_id: str,
                        change_id: str | None = None, prev_head_commit_id: str | None = None,
                        focus: str | None = None, model: str | None = None, effort: str | None = None,
                        reviewers: list[str] | None = None, peer_settings: dict | None = None,
                        thread: str | None = None, testing: str | None = None,
                        evidence: list | None = None, review_only: bool | None = None,
                        read_repos: list | None = None, upstream_sources: list | None = None,
                        change_thread: str | None = None) -> dict:
        """``model``/``effort`` override the config for this reviewer on this thread; a
        follow-up pass keeps the thread's settings unless it gives new ones.

        ``testing`` is the author's note on how this head was tested (#93): shown to the
        reviewers of this head, labelled as the author's unchecked claim.

        ``reviewers`` (instead of ``reviewer``) names several required reviewers: they review
        one at a time on one thread, and the change is ready once all approve the same head
        (#47).  Their model/effort go in ``peer_settings``, e.g. {"codex": {"effort": "high"}}.

        ``review_only`` marks a review whose initiator isn't the change's author (#145), say a
        colleague's pull request: a request for changes waits for the author's next head (which
        the initiator requests as a follow-up) or for finish_review, not for the initiator's
        fix.  It is set when the review starts and kept by its follow-ups.

        ``read_repos``: other allow-listed repositories the reviewers may read, as read-only
        copies of one commit each (#118; see _read_repos).  Only the request that starts a
        review takes them; its follow-ups keep them.

        ``upstream_sources``: third-party files at a pinned commit that agent-bus fetches for
        the reviewers to read (#300; see _upstream).  Like ``read_repos``, only the request that
        starts a review takes them.

        A head that is a published change proposal (#17 stage 2) is found by its commit, whether or
        not ``change_thread`` names it (which must then agree): the review records which proposal
        it is (``refs["change"]``), its prompt says so, and the proposal's participant can't be its
        only required reviewer (SELF_REVIEW)."""
        if review_only is not None and not isinstance(review_only, bool):
            raise ValueError("review_only must be true or false")
        self._focus_note = None  # set by _post_focus when a follow-up's focus is a repeat (#313)
        if testing is not None and (not isinstance(testing, str) or len(testing) > MAX_TESTING_NOTE):
            raise ValueError(f"testing must be a note of at most {MAX_TESTING_NOTE} characters")
        testing = (testing.strip() or None) if testing is not None else None
        # Read-only items shown to every reviewer of the thread (#114); a later request may amend them (#265).
        evidence = ev.check(evidence)
        if reviewers is not None:
            if reviewer is not None:
                raise ValueError("give `reviewer` or `reviewers`, not both")
            if model or effort:
                raise ValueError("with `reviewers`, set each reviewer's model/effort in peer_settings")
            if not isinstance(reviewers, list) or not reviewers:
                raise ValueError("reviewers must be a non-empty list of agents")
            if len(reviewers) == 1:  # one required reviewer: the plain review
                reviewer = reviewers[0]
                extra = set(peer_settings or {}) - {reviewer}
                if extra:
                    raise ValueError(f"peer_settings names {sorted(extra)[0]!r}, which isn't a reviewer here")
                if self.config.is_peer(reviewer):  # unknown agents are refused just below
                    given = self.config.check_settings(reviewer, (peer_settings or {}).get(reviewer, {}))
                    model, effort = given.get("model"), given.get("effort")
            else:
                return self._request_reviews(reviewers, repo, base_commit_id, head_commit_id, change_id,
                                             prev_head_commit_id, focus, peer_settings, thread, testing,
                                             evidence, review_only, read_repos, upstream_sources, change_thread)
        elif peer_settings:
            raise ValueError("peer_settings goes with `reviewers`; use model/effort with a single `reviewer`")
        # One of this machine's, or ``agent@host`` on a configured host (#18 stage 2).
        if not self.config.is_peer(reviewer) or reviewer == self.agent:
            raise ValueError("reviewer must be one of the other agents" + self._own_agent_hint(reviewer))
        if thread is not None and self._names_retry(thread, reviewer, repo, base_commit_id, head_commit_id,
                                                     prev_head_commit_id):
            # The retry call (#154): a parked review's failed pass, or one reviewer's pass on a
            # review by several.  Otherwise `thread` names the single-reviewer review a
            # follow-up continues (#402).
            return self._single_retry(thread, reviewer, repo, base_commit_id, head_commit_id, prev_head_commit_id,
                                      evidence, review_only, read_repos, upstream_sources, change_thread)
        override = self.config.check_settings(reviewer, {"model": model, "effort": effort})
        self.config.require_available(reviewer, "reviewer")
        self._check_review_ids(base_commit_id, head_commit_id, prev_head_commit_id, change_id)
        if thread is not None and prev_head_commit_id is None:
            raise ValueError("`thread` names the review to continue; it needs prev_head_commit_id")
        repo_path = self._allowed_repo(repo)
        base_commit_id, head_commit_id, prev_head_commit_id = self._resolve_review_ids(
            repo_path, base_commit_id, head_commit_id, prev_head_commit_id)
        read = self._read_repos(read_repos, repo_path)
        if prev_head_commit_id is None:  # a follow-up's turns meet the worker's gate (#32)
            self._isolation_check(reviewer, repo_path, read, "review")
        upstream_files = self._upstream(upstream_sources, repo_path, read)
        request = [base_commit_id, prev_head_commit_id, head_commit_id]
        refs = {"reviewer": reviewer, "repo": repo_path, "change_id": change_id,
                "base_commit_id": base_commit_id, "head_commit_id": head_commit_id,
                "prev_head_commit_id": prev_head_commit_id, "focus": focus, "last_focus": focus,
                "testing": testing, "heads": [head_commit_id],  # every head this thread has been asked to review
                **self._budget_refs()}
        if evidence:
            refs["evidence"] = evidence
        if read:
            refs["read_repos"] = read
        if upstream_files:
            refs["upstream_sources"] = upstream_files
        if review_only:
            refs["review_only"] = True
        if override:
            refs["peer_settings"] = {reviewer: override}
        # Last of the checks (it uses the network), before anything exists: a reviewer on another
        # machine is asked whether it can take a review (#18 stage 2), with the settings its
        # pass would run with: the thread's kept ones, then this request's (codex-7).
        probed = None
        if cfg.is_remote(reviewer):
            self._remote_review_search([reviewer], repo_path)
            probed = self._admit_review([reviewer])
        self.bus.reap()
        # Follow-up pass: same thread, so the worker resumes the reviewer's conversation.
        # The lineage lookup and every busy/stale decision and write happen in one IMMEDIATE
        # transaction, so concurrent follow-ups serialize and a loser changes nothing.
        with self.bus.tx():
            # The head's provenance (#17 stage 2), read in the transaction that pins the review
            # (codex-2 on #376).  A follow-up's refs are built anew, so another head drops it.
            prov = changes.review_provenance(self.bus, head_commit_id, change_thread, [reviewer])
            if prov:
                refs["change"] = prov
            previous = (self._previous_review(reviewer, repo_path, prev_head_commit_id, request, review_only,
                                              change_id, thread)
                        if prev_head_commit_id else None)
            if previous:
                t = previous
                self._join(t["id"])  # with the follow-up, in its transaction (#322)
                old = t["refs"] or {}
                # Merged into what it has when this request runs a new pass (#265).
                amended = self._amended_evidence(t, evidence, head_commit_id, t["round"] + 1)
                self._no_followup_read(t, read, upstream_files)
                self._same_review_only(t, review_only)
                refs.pop("evidence", None)
                if old.get("evidence"):
                    refs["evidence"] = old["evidence"]  # kept for every later pass and fresh session
                refs.pop("read_repos", None)
                if old.get("read_repos"):
                    refs["read_repos"] = old["read_repos"]  # pinned when the review started (#118)
                refs.pop("upstream_sources", None)
                if old.get("upstream_sources"):
                    refs["upstream_sources"] = old["upstream_sources"]  # the same (#300)
                refs.pop("review_only", None)
                if old.get("review_only"):
                    refs["review_only"] = True  # set when the review started (#145)
                current = old.get("head_commit_id")
                active = self.bus._one("SELECT * FROM jobs WHERE thread_id=? AND status IN ('queued','running')",
                                       t["id"])
                # Idempotent only as a repeat of the request that pinned the thread's current
                # revision (#59); an older request is new work, or stale.
                repeat = self._pinned_request(t) == request
                same = self._revision_pass(t) if repeat else None
                if same and self._pass_gave_verdict(t, same) and prev_head_commit_id == head_commit_id:
                    # Evidence since this pass asked for changes makes the same-head request a
                    # new pushback (#71), not a retry of the one that pinned this pass: a note
                    # since the verdict, or a focus if it hasn't been pushed back on yet.  A pass
                    # whose worker failed after posting its verdict counts as given (#146).
                    mine = self.bus.last_verdict(t["id"], reviewer)
                    fresh = (old.get("pushbacks") or {}).get(reviewer) != current
                    if self._single_pushback(t, mine, base_commit_id, head_commit_id) and (
                            self._note_since(t, mine["id"]) is not None
                            or (fresh and self._new_focus(focus, self._last_focus(old)))):
                        repeat, same = False, None
                if repeat and amended is not None:
                    self._repeat_evidence(t)
                if repeat and same is None:
                    # Pinned to this request with no pass for it (a thread #59 left without
                    # one): queue that pass now, or report the one already running.
                    self._quota_check(reviewer, "reviewer", (old.get("peer_settings") or {}).get(reviewer))
                    autoresume.forget(self.bus, t["id"])
                    # Its reviewer's session may never have seen the previous head: full diff.
                    self.bus.set_thread(t["id"], status="open", refs=json.dumps({**old, "full_diff": True}))
                    job_row, created = self.bus.create_job(t["id"], "review",
                                                           {"mode": "followup", "round": t["round"]},
                                                           f"review:{t['id']}:{t['round']}")
                elif same and (same["status"] in ("queued", "running", "done") or self._has_verdict_for_head(t)):
                    # A failed pass that posted its verdict first (a resume resolves an approval) is
                    # as good as done (#143).
                    job_row, created = same, False
                elif same:
                    raise BusError("REVIEW_FAILED", f"the pass for this request on {t['id']} {same['status']} "
                                   f"({same.get('error') or 'see the thread'}); "
                                   f"{resume_call(t['id'], self.agent)} to retry it")
                elif active:
                    raise BusError("REVIEW_BUSY", f"{reviewer} is still on a previous pass ({t['id']}); "
                                   "wait for that verdict, then request this head again")
                elif current != prev_head_commit_id:
                    raise BusError("REVIEW_STALE", f"{t['id']} has moved on to head {str(current)[:12]}; "
                                   "use that as prev_head_commit_id")
                else:
                    self._no_same_head_rerun(t, base_commit_id, head_commit_id)
                    self._check_budget_park(t)
                    # The same head again after a request for changes is a pushback (#71).
                    mine = self.bus.last_verdict(t["id"], reviewer)
                    pushback = self._single_pushback(t, mine, base_commit_id, head_commit_id)
                    if testing is None and (old.get("base_commit_id"), current) == (base_commit_id, head_commit_id):
                        refs["testing"] = old.get("testing")  # the same head keeps its testing note
                    if pushback:
                        self._check_pushback(t, reviewer, mine, focus, (old.get("pushbacks") or {}).get(reviewer)
                                             == current)
                        refs["pushbacks"] = {reviewer: current}
                        refs["pushback_round"] = t["round"] + 1
                    for k in ("followup_budget", "followup_limit"):
                        if old.get(k):
                            refs[k] = old[k]
                    if "new_blocker_follow_ups" in old:  # absent: a review started before #140
                        refs["new_blocker_follow_ups"] = old["new_blocker_follow_ups"]
                    else:
                        refs.pop("new_blocker_follow_ups", None)
                    refs["follow_ups"] = int(old.get("follow_ups") or 0) + 1
                    kept = (old.get("peer_settings") or {}).get(reviewer, {})
                    # The follow-up runs with the thread's settings plus any new ones.
                    self._quota_check(reviewer, "reviewer", {**kept, **override})
                    self._post_focus(t, old, refs, focus, recipient=reviewer)
                    refs["heads"] = [*self._heads(t), head_commit_id]
                    if amended is not None:
                        if (old.get("base_commit_id"), current) == (base_commit_id, head_commit_id):
                            self._repeat_evidence(t, same_head=True)
                        refs["evidence"] = amended
                    if kept or override:
                        refs["peer_settings"] = {reviewer: {**kept, **override}}
                    for k in ("auto_resumes", "debrief_after", "retried", "retries_returned"):
                        # These still count for this thread.
                        if old.get(k):
                            refs[k] = old[k]
                    autoresume.forget(self.bus, t["id"])  # this pass replaces the parked one
                    self.bus.set_thread(t["id"], status="open", round=t["round"] + 1,
                                        goal=f"Review {change_id or head_commit_id[:12]} in "
                                             f"{os.path.basename(repo_path)}")
                    # Scoped to the thread and round: create_job's global dedupe lookup must
                    # never hand back another thread's job (#59) or an earlier round's.
                    job_row, created = self.bus.create_job(t["id"], "review",
                                                           {"mode": "pushback" if pushback else "followup",
                                                            "round": t["round"] + 1},
                                                           f"review:{t['id']}:{t['round'] + 1}")
                    self.bus.set_thread(t["id"], refs=json.dumps(refs))
            else:
                t, job_row, created = self._fresh_review(reviewer, repo_path, refs, override, request, review_only)
            self._check_admitted(probed, t["id"])
        if created:
            worker.launch(self.bus, job_row["id"])
        job = self._job_info(job_row, created)
        t = self.bus.thread(t["id"])
        return self._build_note({"thread": thread_summary(t), "job": job,
                                 "review": self.bus.review_standings(t["id"]),
                                 "next": f"Call wait(\"{t['id']}\") for the verdict, or check inbox later.",
                                 **self._focus_result(), **self._tools_note(t, [reviewer], created)}, t)

    def _stamp_change(self, tid: str, head: str, prov: dict | None) -> None:
        """Record on a review of several reviewers which change proposal its current head is
        (``refs["change"]``, #17 stage 2), or that it is none: their follow-ups keep the old refs."""
        t = self.bus.thread(tid)
        refs = dict(t["refs"] or {})
        if refs.get("head_commit_id") != head or refs.get("change") == prov:
            return
        if prov:
            refs["change"] = prov
        else:
            refs.pop("change", None)
        self.bus.set_thread(tid, refs=json.dumps(refs))

    def _focus_result(self) -> dict:
        note = getattr(self, "_focus_note", None)
        return {"focus": note} if note else {}

    def _tools_note(self, t: dict, reviewers: list[str], created: bool) -> dict:
        """A ``reviewer_tools`` note on the request that starts a review whose reviewers run commands
        in a repo that tracks a lockfile, while the config gives them no test tools or dependencies
        (#467).  Never raises: it is only advice."""
        if not created or len(self.bus.jobs(t["id"])) != 1:  # its first job: no follow-up, nor a retry
            return {}
        from . import reviewtools
        refs = t["refs"] or {}
        try:
            conf = cfg.Config.load()  # what the worker will read (as for ``_build_note``)
            if not reviewtools.applies(conf, refs["repo"]) \
                    or not any(self._runs_commands(conf, r, refs["repo"]) for r in reviewers):
                return {}
            gaps = reviewtools.missing(conf, refs["repo"], reviewtools.files_at(refs["repo"], refs["head_commit_id"]))
        except Exception:  # noqa: BLE001 - the review itself is already on its way
            return {}
        return {"reviewer_tools": reviewtools.notice(gaps)} if gaps else {}

    @staticmethod
    def _runs_commands(conf: cfg.Config, reviewer: str, repo: str) -> bool:
        """Whether ``reviewer``'s turns may run commands in a repo that lets them."""
        from .peers import adapter
        if cfg.is_remote(reviewer):
            return False
        ad = adapter(reviewer, conf, repo=repo)
        return ad.runs_commands and not ad.commands_unavailable()

    def _build_note(self, res: dict, t: dict) -> dict:
        """``res`` with a ``build`` note, for a pass in a ``self_hosted_reviews`` repo (#188):
        which build will run it, as far as the head's files tell (read from git, never run)."""
        refs = t["refs"] or {}
        if (res.get("job") or {}).get("status") != "queued":
            return res
        try:
            conf = cfg.Config.load()  # what the worker will read, not this server's copy from its start
        except Exception:  # noqa: BLE001 - the worker reports a broken config itself
            return res
        if not conf.self_hosted_review(refs["repo"]):
            return res
        h = refs["head_commit_id"][:12]
        if not conf.head_builds(refs["repo"]):
            why = "head builds are off (self_hosted_build_timeout_s is 0)"
        else:
            why = headbuild.predict(refs["repo"], refs["head_commit_id"], refs.get("base_commit_id"))
        if why:
            res["build"] = (f"Expect the installed build to run this review: head {h}'s own build can't ({why}). "
                            "The worker checks again when the pass starts.")
        else:
            res["build"] = (f"Head {h}'s own build will run this review once nix has built it (minutes when it "
                            "isn't cached; wait's progress shows the build). If the build or its checks fail, "
                            "the installed build runs it instead, and a `prompts` event says why.")
        return res

    @staticmethod
    def _no_followup_evidence(t: dict, evidence: list | None) -> None:
        """A retry reruns the failed pass with the evidence it had (#114)."""
        if evidence and ev.amend(ev.of(t), evidence, "", 0) is not None:
            raise ValueError(f"a retry reruns {t['id']}'s failed pass with the evidence it had; send new "
                             "evidence with your next head")

    @staticmethod
    def _amended_evidence(t: dict, evidence: list | None, head: str, round_: int) -> list | None:
        """A later request's ``evidence`` merged into the review's (#265): an item with a title
        it has replaces that one, any other is added; None when it changes nothing."""
        return ev.amend(ev.of(t), evidence, head, round_)

    @staticmethod
    def _repeat_evidence(t: dict, same_head: bool = False) -> None:
        """New evidence goes only with a new head (#265): a repeat of the request that pinned
        the current pass runs no new pass, and a pushback on the same head would change what an
        approval of that head was given (codex-3)."""
        why = ("a pushback reruns only the reviewer that asked for changes, while approvals of this head "
               "stand on the evidence they were given" if same_head else
               f"this repeats the request {t['id']}'s current pass was made for, and no new pass would show it")
        raise ValueError(f"evidence changes only with a new head: {why}. Send it with your next head, or post "
                         f"it with send(thread=\"{t['id']}\", ...)")

    @staticmethod
    def _same_review_only(t: dict, review_only: bool | None) -> None:
        """``review_only`` is set when a review starts (#145): a follow-up or repeat that gives
        it must agree; one that leaves it out keeps the thread's."""
        if review_only is not None and review_only != bool((t["refs"] or {}).get("review_only")):
            raise ValueError(f"{t['id']} is {'' if review_only is False else 'not '}a review-only review, and "
                             "review_only can't change once a review has started; leave it out to keep the "
                             "thread's, or start a new review (a request without prev_head_commit_id)")

    @classmethod
    def _pick_mode(cls, ts: list[dict], review_only: bool | None, prev_head: str) -> list[dict]:
        """``_prefer_mode`` for a single reviewer's candidate threads, which must all be able to
        take the request; with the mode left out and reviews of both modes among them, the
        request has to say which (#145)."""
        if review_only is None and len({bool((t["refs"] or {}).get("review_only")) for t in ts}) > 1:
            raise BusError("REVIEW_AMBIGUOUS", "a review-only review and a regular one have both been at head "
                           f"{prev_head[:12]} ({', '.join(t['id'] for t in ts)}); pass review_only=true or false "
                           "to say which one to continue")
        return cls._prefer_mode(ts, review_only)

    @classmethod
    def _prefer_mode(cls, ts: list[dict], review_only: bool | None) -> list[dict]:
        """Of the reviews a follow-up could continue, those of the mode it names, if any (#145):
        reviews of both modes can exist for one diff.  With none of that mode, all of them, so a
        mode change on the one review is refused rather than starting a new one."""
        same = [t for t in ts if not cls._other_mode(t, review_only)]
        return same or ts

    @staticmethod
    def _other_mode(t: dict, review_only: bool | None) -> bool:
        """A fresh request that says which kind of review it is doesn't repeat one of the other
        kind (#145); left out, it repeats either."""
        return review_only is not None and review_only != bool((t["refs"] or {}).get("review_only"))

    @staticmethod
    def _closed(t: dict) -> bool:
        """A review no request continues: cancelled, or finished by its initiator (#145)."""
        return t["status"] == "cancelled" or bool((t.get("refs") or {}).get("finished"))

    @staticmethod
    def _same_evidence(t: dict, evidence: list | None) -> None:
        """A repeat of a request is idempotent only with the evidence its review started with
        (#114): other evidence is refused rather than reported as seen by reviewers that never
        got it, or put on a second thread that a follow-up couldn't tell apart."""
        if ((t["refs"] or {}).get("evidence") or None) != (evidence or None):
            raise ValueError(f"{t['id']} already reviews this request with "
                             f"{'other' if (t['refs'] or {}).get('evidence') else 'no'} evidence, and evidence "
                             "can't be changed on a review. Repeat the request with the same evidence, or post "
                             f"anything new with send(thread=\"{t['id']}\", ...)")

    def _fresh_review(self, reviewer: str, repo_path: str, refs: dict, override: dict,
                      request: list, review_only: bool | None = None) -> tuple[dict, dict, bool]:
        """Start a single-reviewer thread, or return the one this exact request started while it
        is still pinned to this request and its pass hasn't failed (a failed one is retried on a
        new thread).  Runs inside the caller's transaction."""
        base, prev, head = request
        # The requester is part of the key: two agents asking for the same review each get
        # their own thread, so each verdict reaches the agent that asked.  Follow-up passes
        # use thread-scoped keys, so this only ever finds fresh reviews (#59).
        key = f"review:{self.agent}:{repo_path}:{reviewer}:{prev or base}:{head}"
        for row in self.bus._all("SELECT thread_id FROM jobs WHERE dedupe_key=? GROUP BY thread_id"
                                 " ORDER BY MAX(created_at) DESC", key):
            t = self.bus.thread(row["thread_id"])
            if self._closed(t) or self._pinned_request(t) != request or self._other_mode(t, review_only):
                continue  # moved on to another diff, ended, or another kind of review: new work
            # Checked whatever its pass's state: a failed one stays resumable, so a retry with
            # other evidence on a new thread would leave two reviews of this head.
            self._same_evidence(t, refs.get("evidence"))
            self._same_read(t, refs.get("read_repos"), refs.get("upstream_sources"))
            if review_only is None:
                # Left out: the newest matching review's mode, kept by a retry of it, and older
                # reviews of the other mode aren't this one (#145).
                review_only = bool((t["refs"] or {}).get("review_only"))
                if review_only:
                    refs["review_only"] = True
            latest = self._revision_pass(t)
            if latest and (latest["status"] in ("queued", "running", "done") or self._has_verdict_for_head(t)):
                # Idempotent, including a pass `agent-bus resume` restarted, and a failed one that
                # posted its verdict first (#143).
                self._join(t["id"])  # in this transaction (#322)
                return t, latest, False
        self._quota_check(reviewer, "reviewer", override)
        goal = f"Review {refs['change_id'] or head[:12]} in {os.path.basename(repo_path)}"
        t = self.bus.create_thread("review", goal, [self.agent, reviewer], initiator=self.agent,
                                   initiator_session=self.session_id, max_rounds=1,
                                   max_messages=self.config.max_messages, repo=repo_path, refs=refs)
        self.bus.set_thread(t["id"], round=1)
        # No dedupe inside create_job: its lookup can't tell whether a thread has moved on.
        job_row, created = self.bus.create_job(t["id"], "review", {"mode": "first", "round": 1}, None)
        self.bus.conn.execute("UPDATE jobs SET dedupe_key=? WHERE id=?", (key, job_row["id"]))
        return t, job_row, created

    def _budget_refs(self) -> dict:
        """A new review's follow-up count and budget (#71): a warning once the author has made
        ``review_followup_budget`` follow-up requests, the human after twice as many."""
        b = self.config.review_followup_budget
        return {"follow_ups": 0, "followup_budget": b, "followup_limit": 2 * b, "new_blocker_follow_ups": []}

    def _over_budget(self, t: dict, resuming: bool = False) -> bool:
        """Whether a review is held for the human by its follow-up limit (#71): parked for
        that, or past the limit with someone still asking for changes (a worker can die
        between posting that verdict and parking the thread).  When ``resuming``, a pushback
        pass still due its verdict isn't: the resume reruns it within the limit."""
        if t["kind"] != "review":
            return False
        refs = t["refs"] or {}
        if refs.get("review_only"):
            return False  # no follow-up limit (#148), even if an older build parked it for one
        if t["status"] == "needs_human" and refs.get("budget_parked"):
            return True
        p = review_progress(t)
        if not over_followup_limit(p):
            return False
        if resuming and self._pushback_pending(t):
            return False  # a pushback still to give its verdict: let it finish (a quota resume retries it)
        return bool(self.bus.review_standings(t["id"])["changes_requested"])

    def _pushback_pending(self, t: dict) -> bool:
        """Whether the current pass is a pushback still due its verdict (#71)."""
        return (t["refs"] or {}).get("pushback_round") == t["round"] and not any(
            m["round"] == t["round"] for m in self._verdicts(t))

    def _verdicts(self, t: dict) -> list[dict]:
        return [m for m in self.bus.history(t["id"])["messages"] if m["kind"] == "review_verdict"]

    def _check_budget_park(self, t: dict) -> None:
        """Refuse a follow-up on a review held for the human by its follow-up limit."""
        if self._over_budget(t):
            p = review_progress(t)
            if self._pushback_pending(t):
                # A resume reruns that pushback at the same limit; it doesn't raise it (#87).
                raise BusError("REVIEW_LIMIT_REACHED", f"{t['id']} is at its limit of {p['followup_limit']} "
                               "follow-up requests and its pushback pass is still due its verdict: wait for "
                               f"that verdict (if the pass stopped, {resume_call(t['id'], self.agent)} "
                               "to rerun it). If it still asks for changes, the review waits for the "
                               "human user before another revision")
            raise BusError("REVIEW_LIMIT_REACHED", f"{t['id']} still had changes requested after "
                           f"{p['follow_ups']} follow-up requests, so it is parked: settle the "
                           f"open findings with the human user, or {resume_call(t['id'], self.agent)} to allow more "
                           "follow-ups, then request review again")

    @staticmethod
    def _single_pushback(t: dict, mine: dict | None, base: str, head: str) -> bool:
        """Whether a single-reviewer request is a same-head pushback (#71): the reviewer's
        verdict in the current pass asked for changes on this very base and head."""
        refs = t["refs"] or {}
        return (mine is not None and mine["round"] == t["round"] and mine["data"].get("verdict") == "request_changes"
                and head == refs.get("head_commit_id") == mine["data"].get("head_commit_id")
                and base == refs.get("base_commit_id") == mine["data"].get("base_commit_id", base))

    def _note_since(self, t: dict, after: int) -> int | None:
        """The requester's (or the human user's) newest note on ``t`` after message ``after``."""
        # Replies `agent-bus pr update` relayed from the pull request count too (#151).
        row = self.bus._one("SELECT MAX(id) AS id FROM messages WHERE thread_id=? AND kind='message'"
                            " AND sender IN (?,?,?) AND id>?", t["id"], self.agent, HUMAN, PR_RELAY, after)
        return row["id"] if row else None

    def _new_pushback(self, t: dict, focus: str | None) -> bool:
        """Whether a repeat of the same-head request that pinned ``t``'s revision is a new
        pushback (#71) rather than a retry: someone asks for changes and the author has sent
        a note since that verdict, or gives a focus for a reviewer not yet pushed back on."""
        standing = self.bus.review_standings(t["id"])
        if not standing["changes_requested"]:
            return False
        target = self._pushback_target(t, standing)
        verdict = self.bus.last_verdict(t["id"], target)
        if (t["refs"] or {}).get("pushback_round") == t["round"]:
            # The pushback pass this request started gave no verdict yet: a retry, not new.
            ran = self.bus.last_verdict(t["id"], (t["refs"] or {}).get("reviewer") or target)
            if ran is None or ran["round"] < t["round"]:
                return False
        fresh = target not in ((t["refs"] or {}).get("pushbacks") or {})
        # Evidence must postdate the latest pass: a note that started an earlier pushback (to
        # another reviewer, #148) isn't evidence for this one.
        return (self._note_since(t, self._latest_verdict_id(t, verdict["id"])) is not None
                or bool(fresh and self._new_focus(focus, self._last_focus(t["refs"] or {}))))

    @staticmethod
    def _pushback_target(t: dict, standing: dict) -> str:
        """The reviewer a same-head pushback goes to: the first that asked for changes and
        hasn't reconsidered on this revision yet (on a review-only review several may ask at
        once, #148), else the first that asked."""
        used = (t["refs"] or {}).get("pushbacks") or {}
        fresh = [r for r in standing["changes_requested"] if r not in used]
        return (fresh or standing["changes_requested"])[0]

    @staticmethod
    def _new_focus(focus: str | None, pinned: str | None) -> bool:
        """A focus that is evidence for a pushback: given, and not just the focus of the
        request that pinned the pass being repeated (#146)."""
        return bool(focus and focus.strip()) and focus.strip() != (pinned or "").strip()

    @staticmethod
    def _last_focus(refs: dict) -> str | None:
        """The last non-blank focus this review was given (#313), whatever requests since left
        it out: a follow-up's focus is posted for the reviewers only when it differs, since the
        same acceptance criteria reposted each pass were clutter that described round 1's code.
        A review from before #313 has no ``last_focus``: the pinned request's, as before."""
        return refs["last_focus"] if "last_focus" in refs else refs.get("focus")

    def _fresh_focus(self, refs: dict, focus: str | None) -> bool:
        """Whether ``focus`` is new to the review's reviewers.  On a review from before #313,
        whose last focus isn't known (codex-2), any focus is, as it was then."""
        if "last_focus" not in refs:
            return bool(focus and focus.strip())
        return self._new_focus(focus, refs["last_focus"])

    def _post_focus(self, t: dict, old: dict, refs: dict, focus: str | None, **kw) -> None:
        """Post a follow-up's ``focus`` as the author's note when it is new (``_fresh_focus``),
        and remember it in ``refs``; a repeat is left out, and the result says so.  A review
        from before #313 starts tracking it at its first focus."""
        given = bool(focus and focus.strip())
        if given or "last_focus" in old:
            refs["last_focus"] = focus if given else old["last_focus"]
        else:
            refs.pop("last_focus", None)
        if self._fresh_focus(old, focus):
            self.bus.post(t["id"], self.agent, focus, session_id=self.session_id, **kw)
        elif focus and focus.strip():
            self._focus_note = ("focus not posted again: it is the same as the focus this review already has. "
                                "Pass focus only when the acceptance criteria change; a note covers the fixes.")

    def _latest_verdict_id(self, t: dict, at_least: int) -> int:
        row = self.bus._one("SELECT MAX(id) AS id FROM messages WHERE thread_id=? AND kind='review_verdict'", t["id"])
        return max(at_least, (row["id"] if row and row["id"] else 0))

    def _check_pushback(self, t: dict, reviewer: str, verdict: dict, focus: str | None, used: bool,
                        latest: bool = False) -> None:
        """A same-head re-request after ``reviewer`` asked for changes (#71) needs the author's
        evidence (a note sent since that verdict, or ``focus``), once per reviewer and head.
        With ``latest``, the note must postdate the thread's latest verdict (several reviewers
        asking for changes on one head, #148)."""
        head = str(verdict["data"].get("head_commit_id"))[:12]
        if used:
            raise BusError("CHANGES_REQUESTED", f"{reviewer} already reconsidered its findings at head {head} "
                           "after a pushback and still asks for changes; push a fix, or ask the human user")
        after = self._latest_verdict_id(t, verdict["id"]) if latest else verdict["id"]
        if not self._fresh_focus(t["refs"] or {}, focus) and self._note_since(t, after) is None:
            raise BusError("CHANGES_REQUESTED", f"{reviewer} asked for changes at head {head}; push a fix and "
                           "request review of the new head, or, to push back on a finding, `send` a note "
                           "here with your evidence and request the same head again")

    @staticmethod
    def _pinned_request(t: dict) -> list:
        """The request that pinned a single-reviewer thread's current revision: its refs
        hold that request's base, previous head and head (threads from before #59 too)."""
        refs = t["refs"] or {}
        return [refs.get("base_commit_id"), refs.get("prev_head_commit_id"), refs.get("head_commit_id")]

    def _revision_pass(self, t: dict) -> dict | None:
        """The newest job of a single-reviewer thread's current revision (its first or
        follow-up pass, or a resume's retry of it), or None if that revision has none.

        Jobs carry the round they ran for.  Older ones don't, and #59 could advance a thread
        without creating its follow-up job, leaving it open past its first round with no
        active job (a pass that ran would have resolved or parked it).  Only there does an
        older job have to show it ran for the current round: by a message it posted in that
        round, or by its old-style key, which named the request (unless the thread has made
        that same move before, so the key can't tell the rounds apart)."""
        # Review jobs only: a debrief (#91) is no pass of the review.
        row = self.bus._one("SELECT * FROM jobs WHERE thread_id=? AND kind='review' ORDER BY created_at DESC,"
                            " rowid DESC LIMIT 1", t["id"])
        if row is None:
            return None
        newest = self.bus._job(row)
        if "round" in newest["params"]:
            return newest if newest["params"]["round"] == t["round"] else None
        if newest["status"] in ("queued", "running") or t["status"] != "open" or t["round"] == 1:
            return newest
        refs = t["refs"] or {}
        heads, move = self._heads(t), (refs.get("prev_head_commit_id"), refs.get("head_commit_id"))
        old_key = f"review:{t['initiator']}:{t['repo']}:{refs.get('reviewer')}:{move[0]}:{move[1]}"
        if newest["params"].get("mode") == "followup" and newest["dedupe_key"] == old_key \
                and list(zip(heads, heads[1:])).count(move) == 1:
            return newest
        posted = self.bus._one("SELECT 1 FROM messages WHERE thread_id=? AND session_id=? AND round=?",
                               t["id"], f"job:{newest['id']}", t["round"])
        return newest if posted else None

    @staticmethod
    def _check_review_ids(base: str, head: str, prev: str | None, change_id: str | None) -> None:
        for name, value in (("base_commit_id", base), ("head_commit_id", head), ("prev_head_commit_id", prev)):
            if name == "base_commit_id" and _is_root(value):
                continue
            if value is not None and not (isinstance(value, str) and COMMIT_RE.fullmatch(value)):
                raise ValueError(f"{name} must be a commit id: all 40 hex digits, or an unambiguous prefix of "
                                 f"at least 7 (got {str(value)[:50]!r}); {FULL_ID_HINT}"
                                 + ('; or "root" for a repository\'s first commit' if name == "base_commit_id" else ""))
        if change_id is not None and (not CHANGE_RE.fullmatch(change_id) or change_id != change_id.strip()):
            raise ValueError("change_id must be a short label: letters, digits, space and ._/#:+- only (no "
                             "parentheses or newlines), starting with a letter, digit or #, at most 100 "
                             f"characters, e.g. a jj change id (qpvuntsm), a branch (feature/x) or \"PR #12\" "
                             f"(got {change_id[:50]!r})")

    @staticmethod
    def _resolve_review_ids(repo: str, base: str, head: str, prev: str | None) -> tuple[str, str, str | None]:
        """Check a review's pinned commits in ``repo`` before anything is created (#73): resolve
        each id (or unambiguous prefix) to its full commit id, refuse one the repo doesn't have,
        and refuse a base that isn't an ancestor of the head, whose diff would also show
        unrelated changes.  A probe that gives no definite answer lets a full id through: the
        worker checks again and reports a missing commit on the thread."""
        root = _is_root(base)
        if root:  # the repository's first commit (#295): diffed from the empty tree
            base = snapshot.ROOT_COMMIT
        tools = worker.commit_tools(repo)
        given = (("base_commit_id", None if root else base), ("head_commit_id", head), ("prev_head_commit_id", prev))
        if not tools:  # not a jj or git repo: nothing to resolve in, and the worker reports it
            for name, value in given:
                if value is not None and len(value) != 40:
                    raise ValueError(f"{name} must be all 40 hex digits: {repo} is not a jj or git repository, "
                                     "so a prefix can't be resolved")
            return base.lower(), head.lower(), prev and prev.lower()
        out: list[str | None] = []
        for name, value in given:
            if value is None:
                out.append(None)
                continue
            value = value.lower()
            state, ids = worker.resolve_commit(repo, tools, value)
            if state == "found":
                out.append(ids[0])
            elif state == "ambiguous":
                listed = f" ({', '.join(i[:12] for i in ids[:5])}{', ...' if len(ids) > 5 else ''})" if ids else ""
                raise BusError("REVISION_AMBIGUOUS", f"{name} {value} matches more than one commit in "
                               f"{repo}{listed}; pass a longer prefix or the full id: {FULL_ID_HINT}")
            elif state == "missing":
                gone = (" If the previous head is gone for good (amended and garbage-collected), request a "
                        "fresh review without prev_head_commit_id." if name == "prev_head_commit_id" else "")
                raise BusError("REVISION_NOT_FOUND", f"{repo} has no commit {value} ({name}); nothing was "
                               f"created. Check the id: {FULL_ID_HINT}. If the commit exists elsewhere, make it "
                               "available in this repository (push or fetch it; in a jj repo whose commit was "
                               f"made with git, `jj git import`), then request again.{gone}")
            elif len(value) == 40:
                out.append(value)
            else:
                raise BusError("REVISION_NOT_FOUND", f"could not resolve {name} {value} in {repo}: pass the "
                               f"full id ({FULL_ID_HINT})")
        base, head, prev = out[0] or base, out[1], out[2]
        if not root and worker.is_ancestor(repo, tools, base, head) is False:
            raise BusError("REVISION_NOT_ANCESTOR", f"base {base[:12]} is not an ancestor of head {head[:12]} in "
                           f"{repo}, so the diff would also show changes that aren't part of this change; "
                           "nothing was created. Rebase the change onto that base, or pass the commit it is "
                           "based on as base_commit_id (`jj log --no-graph -r 'fork_point(<base> | <head>)' "
                           "-T commit_id` or `git merge-base <base> <head>`).")
        return base, head, prev

    def _request_reviews(self, reviewers: list[str], repo: str, base_commit_id: str, head_commit_id: str,
                         change_id: str | None, prev_head_commit_id: str | None, focus: str | None,
                         peer_settings: dict | None, thread: str | None = None,
                         testing: str | None = None, evidence: list | None = None,
                         review_only: bool | None = None, read_repos: list | None = None,
                         upstream_sources: list | None = None, change_thread: str | None = None) -> dict:
        """Several required reviewers on one thread, one per round (#47).

        The first request starts the first reviewer in the list.  Each approval hands the
        same head to the next reviewer without a valid approval; a request for changes
        waits for the author.  A follow-up (``prev_head_commit_id`` = the thread's current
        head) pins a new revision: a new head or base makes every earlier approval stale.
        It starts the reviewer after the last round's one, which gets the full diff and the
        earlier verdicts and replies or, if it has reviewed before, resumes its own
        conversation with the interdiff from the head it last reviewed (rebase-aware if the
        base has moved since, #75).

        Every decision, write and the reply's snapshot happen in one IMMEDIATE transaction."""
        order: list[str] = []
        for r in reviewers:
            if not self.config.is_peer(r) or r == self.agent:
                raise ValueError(f"each reviewer must be one of the other agents (got {r!r})"
                                 + self._own_agent_hint(r))
            if r in order:
                raise ValueError(f"{r} is listed twice in reviewers")
            order.append(r)
        settings = {}
        for agent, value in (peer_settings or {}).items():
            if agent not in order:
                raise ValueError(f"peer_settings names {agent!r}, which isn't one of the reviewers")
            settings[agent] = self.config.check_settings(agent, value)
        for r in order:
            self.config.require_available(r, "reviewer")
        self._check_review_ids(base_commit_id, head_commit_id, prev_head_commit_id, change_id)
        if thread is not None and prev_head_commit_id is None:
            raise ValueError("`thread` names the review to continue; it needs prev_head_commit_id")
        repo_path = self._allowed_repo(repo)
        base_commit_id, head_commit_id, prev_head_commit_id = self._resolve_review_ids(
            repo_path, base_commit_id, head_commit_id, prev_head_commit_id)
        read = self._read_repos(read_repos, repo_path)
        if prev_head_commit_id is None:  # a follow-up's turns meet the worker's gate (#32)
            for r in order:
                self._isolation_check(r, repo_path, read, "review")
        upstream_files = self._upstream(upstream_sources, repo_path, read)
        goal = f"Review {change_id or head_commit_id[:12]} in {os.path.basename(repo_path)} by {', '.join(order)}"
        request = [base_commit_id, prev_head_commit_id, head_commit_id]
        # Every reviewer on another machine is asked up front (#18), with the settings its pass
        # would run with: the thread's kept ones, then this request's (codex-7).
        probed = None
        if any(cfg.is_remote(r) for r in order):
            self._remote_review_search(order, repo_path)
            probed = self._admit_review(order)
        self.bus.reap()
        with self.bus.tx():
            # In the transaction that pins the review (codex-2 on #376); stamped once it is decided.
            prov = changes.review_provenance(self.bus, head_commit_id, change_thread, order)
            if prev_head_commit_id:
                t = self._previous_review_set(order, repo_path, prev_head_commit_id, base_commit_id, head_commit_id,
                                              change_id, thread, review_only)
                if t:
                    self._join(t["id"])  # with the follow-up, in its transaction (#322)
                    self._no_followup_read(t, read, upstream_files)
                    self._same_review_only(t, review_only)
                    job_row, created = self._followup_reviews(t, order, request, settings, focus, goal, change_id,
                                                              testing, evidence)
                else:  # no lineage: a fresh review that happens to name a previous head
                    t, job_row, created = self._fresh_reviews(order, repo_path, request, settings, focus, goal,
                                                              change_id, testing, evidence, review_only, read,
                                                              upstream_files)
            else:
                t, job_row, created = self._fresh_reviews(order, repo_path, request, settings, focus, goal,
                                                          change_id, testing, evidence, review_only, read,
                                                              upstream_files)
            self._stamp_change(t["id"], head_commit_id, prov)
            self._check_admitted(probed, t["id"])
            t = self.bus.thread(t["id"])
            st = self.bus.review_standings(t["id"])
        if created:
            worker.launch(self.bus, job_row["id"])
        job = self._job_info(job_row, created) if job_row else None
        if job is None:
            nxt = f"Every required reviewer has already approved head {head_commit_id[:12]}; nothing to run."
        else:
            nxt = (f"Call wait(\"{t['id']}\"): {t['refs']['reviewer']} reviews first; each approval hands the "
                   "head to the next reviewer, and a request for changes waits for "
                   + ("the author's next head (or finish_review)." if t["refs"].get("review_only") else "your fix."))
        return self._build_note({"thread": thread_summary(t), "job": job, "review": st, "next": nxt,
                                 **self._focus_result(), **self._tools_note(t, order, created)}, t)

    def _fresh_reviews(self, order: list[str], repo_path: str, request: list, settings: dict,
                       focus: str | None, goal: str, change_id: str | None,
                       testing: str | None = None, evidence: list | None = None,
                       review_only: bool | None = None, read: list | None = None,
                       upstream_files: list | None = None) -> tuple[dict, dict | None, bool]:
        """Start a several-reviewer thread, or return the one this exact request started while
        it is still pinned to this diff (retrying its pass if that failed)."""
        base, prev, head = request
        key = f"reviews:{self.agent}:{repo_path}:{','.join(order)}:{prev or base}:{head}"
        for row in self.bus._all("SELECT thread_id FROM jobs WHERE dedupe_key=? GROUP BY thread_id"
                                 " ORDER BY MAX(created_at) DESC", key):
            t = self.bus.thread(row["thread_id"])
            if (self._closed(t) or (t["refs"] or {}).get("request") != request
                    or (t["refs"] or {}).get("change_id") != change_id or self._other_mode(t, review_only)):
                continue  # moved on to another diff, another change's or kind of review, or ended: new work
            self._same_evidence(t, evidence)
            self._same_read(t, read, upstream_files)
            self._join(t["id"])  # a repeat (or retry) joins it in this transaction (#322)
            latest = self._revision_job(t)
            if latest and latest["status"] in ("queued", "running", "done"):
                return t, latest, False  # idempotent, including a pass `agent-bus resume` restarted
            # Its pass failed or was cancelled (its worker died): requesting it again retries it
            # on the same thread, once per reviewer per base..head, the same retry as #154's
            # (#199).  Every refusal comes before the retry is spent.
            if self.bus.active_job(t["id"]):  # a debrief (#91): its job would stand in for the retry
                raise BusError("REVIEW_BUSY", f"{t['id']} has a debrief running; request this review again "
                               "once it has finished")
            return (t, *self._dead_pass_retry(t, latest))

        first = order[0]
        self._quota_check(first, "reviewer", settings.get(first))
        refs: dict[str, Any] = {"reviewers": order, "reviewer": first, "repo": repo_path, "change_id": change_id,
                                "base_commit_id": base, "head_commit_id": head, "prev_head_commit_id": None,
                                "focus": focus, "opening_focus": focus, "last_focus": focus, "testing": testing,
                                "heads": [head],
                                "revision": 0,
                                "request": request, **self._budget_refs()}
        if settings:
            refs["peer_settings"] = settings
        if evidence:
            refs["evidence"] = evidence
        if read:
            refs["read_repos"] = read
        if upstream_files:
            refs["upstream_sources"] = upstream_files
        if review_only:
            refs["review_only"] = True
        t = self.bus.create_thread("review", goal, [self.agent, *order], initiator=self.agent,
                                   initiator_session=self.session_id, max_rounds=1,
                                   max_messages=self.config.max_messages, repo=repo_path, refs=refs)
        if self.agent in (HUMAN, *PR_ACTORS):
            # `agent-bus pr review` opening it (#151): its provenance (#108), with the thread.
            self.bus.record_human_action(t["id"], detail={"open": True, "actor": self.agent})
        self.bus.set_thread(t["id"], round=1)
        # No dedupe inside create_job: its lookup can't tell whether a thread has moved on.
        job_row, created = self.bus.create_job(t["id"], "review", {"mode": "first"}, None)
        self.bus.conn.execute("UPDATE jobs SET dedupe_key=? WHERE id=?", (key, job_row["id"]))
        refs["request_job"] = job_row["id"]
        self.bus.set_thread(t["id"], refs=json.dumps(refs))
        return t, job_row, created

    def _followup_reviews(self, t: dict, order: list[str], request: list, settings: dict,
                          focus: str | None, goal: str, change_id: str | None,
                          testing: str | None = None, evidence: list | None = None) -> tuple[dict | None, bool]:
        base, prev, head = request
        old = t["refs"]
        # Merged into what it has when this request runs a new pass (#265).
        amended = self._amended_evidence(t, evidence, head, t["round"] + 1)
        current = old.get("head_commit_id")
        active = self.bus._one("SELECT * FROM jobs WHERE thread_id=? AND status IN ('queued','running')", t["id"])
        # Idempotent only as a repeat of the request that pinned the thread's current
        # revision; an older request (say, going back to an earlier base) is new work.
        repeat = old.get("request") == request
        if repeat and old.get("request_job") is None:
            if amended is not None:
                self._repeat_evidence(t)
            return None, False  # it pinned a revision with nothing to run
        same = self._revision_job(t) if repeat else None
        if same and self._pass_gave_verdict(t, same) and prev == head and self._new_pushback(t, focus):
            # The same head again, after its pass asked for changes and the author sent
            # evidence: a pushback (#71), not a repeat of the request that pinned it.
            same = None
        if same and amended is not None:
            self._repeat_evidence(t)
        if same and same["status"] in ("queued", "running", "done"):
            return same, False
        if same and self.bus.review_standings(t["id"])["complete"]:
            return self._finish_complete(t, head), False  # every approval is in; it only needs resolving
        if same:
            raise BusError("REVIEW_FAILED", f"the pass for this request on {t['id']} {same['status']} "
                           f"({same.get('error') or 'see the thread'}); "
                           f"{resume_call(t['id'], self.agent)} to retry it")
        if active:
            raise BusError("REVIEW_BUSY", f"{old.get('reviewer')} is still reviewing ({t['id']}); "
                           "wait for that verdict, then request this head again")
        if current != prev:
            raise BusError("REVIEW_STALE", f"{t['id']} has moved on to head {str(current)[:12]}; "
                           "use that as prev_head_commit_id")
        self._no_same_head_rerun(t, base, head)
        self._check_budget_park(t)
        standing = self.bus.review_standings(t["id"])
        # A new base or head is a new revision: every earlier verdict goes stale, even one
        # given on this same base..head before (A -> B -> A).
        new_revision = (base, head) != (old.get("base_commit_id"), current)
        pushback = None
        if not new_revision and standing["changes_requested"]:
            # The same head after a request for changes: a pushback (#71).  The first reviewer
            # that asked for changes reconsiders; every approval of this revision stands.
            pushback = self._pushback_target(t, standing)
            verdict = self.bus.last_verdict(t["id"], pushback)
            self._check_pushback(t, pushback, verdict, focus, pushback in (old.get("pushbacks") or {}), latest=True)
        kept = old.get("peer_settings") or {}
        merged = {a: {**kept.get(a, {}), **settings.get(a, {})} for a in order if kept.get(a) or settings.get(a)}
        heads = self._heads(t)
        revision = old.get("revision", 0) + new_revision
        # A testing note describes a head: a pushback on the same one keeps it unless it brings its own.
        testing = old.get("testing") if testing is None and not new_revision else testing
        refs = {**old, "base_commit_id": base, "head_commit_id": head, "focus": focus, "testing": testing,
                "prev_head_commit_id": None,
                "change_id": change_id if change_id is not None else old.get("change_id"),
                "revision": revision, "request": request,
                "heads": heads if head in heads else [*heads, head]}
        if amended is not None:
            if not new_revision:
                self._repeat_evidence(t, same_head=True)
            refs["evidence"] = amended
        # Who asked for this pass, when not the initiator (#151): the human, PR_AGENT or PR_WATCH
        # continuing a pull request's review someone else started.  Its reviewers are told.
        refs.pop("requested_by", None)
        refs.pop("resumed_by", None)
        if self.agent != t["initiator"]:
            refs["requested_by"] = self.agent
        refs.pop("peer_settings", None)
        refs.pop("retryable", None)  # this request's pass replaces the failed one
        if new_revision:
            refs.pop("pushbacks", None)  # one pushback per reviewer per revision
        if merged:
            refs["peer_settings"] = merged
        # Pin the new revision first: the standings (and so the next reviewer) are judged
        # against it.  Any refusal below rolls this back with the transaction.
        self.bus.set_thread(t["id"], refs=json.dumps(refs))
        nxt = pushback or self.bus.next_reviewer(t["id"], after=old.get("reviewer"))
        job_row, created = None, False
        if nxt is None:
            # Everyone has approved this revision (so base and head are unchanged): leave the
            # thread pinned to the request that got it there, and resolve it if a worker died
            # before doing so.  No pass would show new evidence.
            if amended is not None:
                self._repeat_evidence(t)
            self.bus.set_thread(t["id"], refs=json.dumps(old))
            return self._finish_complete(t, head), False
        self._quota_check(nxt, "reviewer", merged.get(nxt))
        self._post_focus(t, old, refs, focus)
        # Its own last head, for the interdiff (rebase-aware if that verdict was on another
        # base, #75); the worker falls back to the full diff when it can't send one.
        last = self.bus.review_standings(t["id"])["reviewers"][nxt]
        refs.update(reviewer=nxt, prev_head_commit_id=last["head_commit_id"])
        if new_revision or pushback:  # an author follow-up: it counts against the budget (#71)
            refs["follow_ups"] = int(old.get("follow_ups") or 0) + 1
        if pushback:
            refs["pushbacks"] = {**(old.get("pushbacks") or {}), pushback: True}
            refs["pushback_round"] = t["round"] + 1
        autoresume.forget(self.bus, t["id"])  # this pass replaces the parked one
        self.bus.set_thread(t["id"], status="open", round=t["round"] + 1, goal=goal)
        # Scoped to the thread and round: create_job's global dedupe lookup must never
        # hand back another thread's job or an earlier round's.
        job_row, created = self.bus.create_job(t["id"], "review", {"mode": "pushback" if pushback else "followup"},
                                               f"reviews:{t['id']}:{t['round'] + 1}")
        # The job this revision's request started (None: nothing to run), so a repeat
        # reports on this revision's work, never an older revision's.
        refs["request_job"] = job_row["id"] if job_row else None
        self.bus.set_thread(t["id"], refs=json.dumps(refs))
        return job_row, created

    def _single_retry(self, thread: str, reviewer: str, repo: str, base: str, head: str, prev: str | None,
                      evidence: list | None, review_only: bool | None, read_repos: list | None = None,
                      upstream_sources: list | None = None, change_thread: str | None = None) -> dict:
        """The retry call (#154): ``reviewer`` with ``thread``, which names the parked review,
        so the retry never lands on another review of the same head, and ``reviewer`` the one
        whose pass failed, so it never spends another reviewer's offer (on a review with
        several reviewers too)."""
        self._check_review_ids(base, head, prev, None)
        repo_path = self._allowed_repo(repo)
        base, head, prev = self._resolve_review_ids(repo_path, base, head, prev)
        # Its machine is asked before the retry is spent (#18), with the thread's own settings
        # for this reviewer, which the retried pass runs with (codex-7).
        probed = None
        if cfg.is_remote(reviewer):
            self._remote_review_search([reviewer], repo_path)
            probed = self._admit_review([reviewer])
        elif self.bus._one("SELECT id FROM threads WHERE id=?", thread):
            # A pass the launch gate would refuse spends nothing: it is refused here, and the
            # same call works once the live check passes (#483).
            parked = self.bus.thread(thread)
            if parked["initiator"] == self.agent and (worker.retry_offer(parked) or {}).get("reviewer") == reviewer:
                self._isolation_check(reviewer, repo_path, (parked["refs"] or {}).get("read_repos"), "review")
        self.bus.reap()
        with self.bus.tx():
            row = self.bus._one("SELECT id FROM threads WHERE id=?", thread)
            t = self.bus.thread(thread) if row else {}
            self._check_admitted(probed, t.get("id"))
            refs = t.get("refs") or {}
            if t.get("kind") != "review" or t["initiator"] != self.agent or refs.get("repo") != repo_path \
                    or reviewer not in (refs.get("reviewers") or [refs.get("reviewer")]) or prev != head:
                raise ValueError("`thread` goes with `reviewers` (reviews by several reviewers), except to retry "
                                 "one reviewer's failed pass at the same head (prev_head_commit_id = "
                                 "head_commit_id; see its next_action); with one `reviewer` it names your review "
                                 "of this repo by that reviewer, to continue it from a head it has seen or to "
                                 "retry its failed pass")
            self._no_followup_evidence(t, evidence)
            self._no_followup_read(t, read_repos, upstream_sources)
            self._same_review_only(t, review_only)
            # Before the retry is spent: a change_thread must match this head's proposal, and the
            # writer may still not be the review's only required reviewer (codex-4 on #376).
            changes.review_provenance(self.bus, head, change_thread, refs.get("reviewers") or [refs.get("reviewer")])
            active = self.bus._one("SELECT * FROM jobs WHERE thread_id=? AND status IN ('queued','running')", t["id"])
            retry = self._initiator_retry(t, reviewer, [base, prev, head], active)
            if retry is None and active is not None:
                raise BusError("REVIEW_BUSY", f"{t['id']} has a pass running; wait for it")
            if retry is None:
                raise BusError("REVIEW_FAILED", f"{t['id']} has no retry to offer for this request: the retry "
                               "call is the one its next_action gives (the same base and head, and "
                               "prev_head_commit_id = head), and only while it offers one. "
                               + (f"To rerun the pass, {resume_call(t['id'], self.agent)}."
                                  if t["status"] == "needs_human" else "Check its next_action."))
            job_row, created = retry
        if created:
            worker.launch(self.bus, job_row["id"])
        t = self.bus.thread(t["id"])
        return self._build_note({"thread": thread_summary(t), "job": self._job_info(job_row, created),
                                 "review": self.bus.review_standings(t["id"]),
                                 "next": f"Call wait(\"{t['id']}\") for the verdict, or check inbox later."}, t)

    def _names_retry(self, thread: str, reviewer: str, repo: str, base: str, head: str,
                     prev: str | None) -> bool:
        """Whether a single ``reviewer``'s request with ``thread`` is the retry call (#154),
        not a follow-up of the review it names (#402): ``thread`` is a review by several
        reviewers (with one ``reviewer``, only a retry names it), or a single-reviewer review
        asked again at its current base and head (prev_head_commit_id = head_commit_id) while
        it is parked for the human user, or once that reviewer's retry there resolved it (a
        repeat of the retry call, which reopens nothing).  _single_retry refuses what isn't
        the retry it offers, as before; anything else, a finished review included, is a
        follow-up pinned to ``thread``, which _previous_review checks."""
        row = self.bus._one("SELECT id FROM threads WHERE id=?", thread)
        if row is None:
            return True  # _single_retry's refusal, as before
        t = self.bus.thread(thread)
        refs = t["refs"] or {}
        if t["kind"] != "review" or refs.get("finished") or t["status"] == "cancelled":
            return False  # refused as a follow-up: not a review, THREAD_CLOSED, or not yours
        if refs.get("reviewers"):
            return True
        if prev is None or refs.get("reviewer") != reviewer:
            return False
        if t["status"] == "resolved":
            # Resolved by the retry itself (its pass is the thread's latest): a repeat of the
            # retry call, which reopens nothing.  Resolved otherwise: a repeat of a follow-up.
            last = self.bus._one("SELECT dedupe_key FROM jobs WHERE thread_id=? AND kind='review'"
                                 " ORDER BY created_at DESC, rowid DESC LIMIT 1", t["id"])
            if not last or last["dedupe_key"] != worker.retry_key(t, reviewer):
                return False
        elif t["status"] != "needs_human":
            return False  # open: a pushback, a repeat or a busy pass, as without `thread`
        self._check_review_ids(base, head, prev, None)
        base, head, prev = self._resolve_review_ids(self._allowed_repo(repo), base, head, prev)
        return prev == head and (base, head) == (refs.get("base_commit_id"), refs.get("head_commit_id"))

    def _initiator_retry(self, t: dict, reviewer: str, request: list,
                         active: dict | None) -> tuple[dict, bool] | None:
        """Rerun a failed pass once (#154): ``request`` names the thread's current base and
        head with prev_head_commit_id = head, on a thread park_failed_pass left with an unused
        retry offer for ``reviewer``.  The same pass a human resume would run (mode retry, same
        round), for that reviewer; it isn't a follow-up, so the budget doesn't count it.  None
        if this request isn't that retry."""
        base, prev, head = request
        old = t["refs"] or {}
        offer = worker.retry_offer(t)
        if offer is None or offer["reviewer"] != reviewer or active is not None or prev != head \
                or (base, head) != (old.get("base_commit_id"), old.get("head_commit_id")):
            return None
        self.config.require_available(reviewer, "reviewer")  # before the retry is spent
        self._quota_check(reviewer, "reviewer", (old.get("peer_settings") or {}).get(reviewer))
        autoresume.forget(self.bus, t["id"])
        refs = {k: v for k, v in old.items() if k != "retryable"}
        refs["retried"] = [*(old.get("retried") or []), offer["key"]]
        self.bus.set_thread(t["id"], status="open", refs=json.dumps(refs))
        return self.bus.create_job(t["id"], "review", {"mode": "retry", "round": t["round"]},
                                   worker.retry_key(t, reviewer))

    def _dead_pass_retry(self, t: dict, latest: dict | None) -> tuple[dict | None, bool]:
        """Retry the failed or cancelled pass of a several-reviewer review's first request
        (#199), charged to the reviewer it reruns at ``refs["retried"]``, like
        _initiator_retry.  A worker that died after posting a verdict reruns only what was
        left: a thread with every approval in is resolved, and one with an approval hands the
        head on, so the reviewer due next is the one charged.  Refused, with nothing spent,
        once that reviewer's retry is used, with no room left for its verdict, with the
        reviewer out of usage, or on a thread parked for the human user."""
        old = t["refs"] or {}
        if self.bus.review_standings(t["id"])["complete"]:
            return self._finish_complete(t, old["head_commit_id"]), False
        reviewer, why = worker.dead_pass_retry(self.bus, t)
        if t["status"] == "needs_human" and not worker.MissingRevision.failed(latest, old):
            # Parked for the human (out of usage, a format change, a config error, an unusable
            # verdict) by a worker that died before ending its job, an older build's included:
            # only a missing commit's park offers the repeat itself.
            why = "it waits for the human user (see its latest system notice)"
        if why:
            raise BusError("REVIEW_FAILED", f"the pass for this request on {t['id']} "
                           f"{latest['status'] if latest else 'did not run'} "
                           f"({(latest or {}).get('error') or 'see the thread'}) and {why}; "
                           f"{resume_call(t['id'], self.agent)} to retry it")
        self._quota_check(reviewer, "reviewer", (old.get("peer_settings") or {}).get(reviewer))
        autoresume.forget(self.bus, t["id"])  # this retry replaces any planned one
        refs = {k: v for k, v in old.items() if k != "retryable"}
        refs["retried"] = [*(old.get("retried") or []), f"{reviewer}@{worker.revision_key(old)}"]
        self.bus.set_thread(t["id"], status="open", refs=json.dumps(refs))
        return self.bus.create_job(t["id"], "review", {"mode": "retry", "round": t["round"]},
                                   worker.retry_key(t, reviewer))

    def _no_same_head_rerun(self, t: dict, base: str, head: str) -> None:
        """Refuse any request that would rerun a parked review's current base..head (#154): a
        plain follow-up, a repeat or a pushback.  Only its offered retry (checked first) or a
        resume reruns it, so the retry cap and the human-only parks (out of usage,
        format drift) hold.  An approved review only needs resolving, which the usual path does."""
        old = t["refs"] or {}
        if t["status"] != "needs_human" or (base, head) != (old.get("base_commit_id"), old.get("head_commit_id")) \
                or old.get("budget_parked") or self.bus.review_standings(t["id"])["complete"]:
            return  # (a budget park is refused next, with REVIEW_LIMIT_REACHED)
        offer = worker.retry_offer(t)
        raise BusError("REVIEW_FAILED", f"{t['id']} waits for the human user at head {head[:12]}"
                       + (f"; {worker.retry_call(t, offer['reviewer'])}" if offer else
                          f" (see its latest system notice): {resume_call(t['id'], self.agent)} to rerun it"))

    def _finish_complete(self, t: dict, head: str) -> None:
        """Resolve a review whose approvals are all in (a worker died before it could), with
        the completion notice.  Returns None: there's no job to report."""
        if self.bus.transition(t["id"], "resolved", frm=("open", "needs_human")):
            keep.sweep(self.bus, t["id"])
            self.bus.post(t["id"], SYSTEM, f"Review complete: every required reviewer approved head "
                          f"{head[:12]}.\n{worker.format_review(self.bus.review_standings(t['id']))}",
                          kind="status", recipient=None if t["initiator"] == HUMAN else t["initiator"])
        return None

    def _revision_job(self, t: dict) -> dict | None:
        """The newest job since the one that pinned the thread's current revision (a resume
        retry counts), or None if there's none."""
        pin = self.bus._one("SELECT created_at FROM jobs WHERE id=?", (t["refs"] or {}).get("request_job"))
        if pin is None:
            return None
        row = self.bus._one("SELECT * FROM jobs WHERE thread_id=? AND kind='review' AND created_at>=?"
                            " ORDER BY created_at DESC, rowid DESC LIMIT 1", t["id"], pin["created_at"])
        return self.bus._job(row) if row else None

    def _previous_review_set(self, reviewers: list[str], repo: str, prev_head: str, base: str, head: str,
                             change_id: str | None, thread: str | None,
                             review_only: bool | None = None) -> dict | None:
        """The requester's several-reviewer thread (same reviewers, same repo) to continue.

        ``thread`` names it outright.  Otherwise, among the threads that have seen
        ``prev_head`` (with a ``change_id``: those with that label, else unlabelled ones):
        the one this exact request pinned (a repeat), else the only one.  No guessing
        between several: that is REVIEW_AMBIGUOUS, settled by ``thread`` or ``change_id``."""
        if thread is not None:
            t = self.bus.thread(thread)
            refs = t["refs"] or {}
            if (t["kind"] != "review" or (t["initiator"] != self.agent and not self._mapped_pr(t)) or t["repo"] != repo
                    or set(refs.get("reviewers") or []) != set(reviewers) or t["status"] == "cancelled"):
                raise ValueError(f"{thread} is not your review of this repo by {', '.join(reviewers)}")
            if refs.get("finished"):
                raise BusError("THREAD_CLOSED", f"{thread} was finished with finish_review; start a new review "
                               "(without `thread`) to review this change again")
            if prev_head not in self._heads(t):
                raise BusError("REVIEW_STALE", f"{thread} has never been at head {prev_head[:12]}")
            return t
        found = []
        for r in self.bus._all("SELECT id FROM threads WHERE kind='review' AND initiator=? AND repo=?"
                               " ORDER BY created_at DESC", self.agent, repo):
            t = self.bus.thread(r["id"])
            refs = t["refs"] or {}
            if set(refs.get("reviewers") or []) == set(reviewers) and not self._closed(t) \
                    and prev_head in self._heads(t):
                found.append(t)
        if change_id is not None:
            # The label is the strongest signal: threads with it, else unlabelled ones (the
            # request adds the label), never threads labelled otherwise.
            found = ([t for t in found if t["refs"].get("change_id") == change_id]
                     or [t for t in found if t["refs"].get("change_id") is None])
        found = self._prefer_mode(found, review_only)
        exact = [t for t in found if t["refs"].get("request") == [base, prev_head, head]]
        if exact:
            found = exact
        if len(found) > 1:
            raise BusError("REVIEW_AMBIGUOUS", "several of your reviews by these reviewers have been at head "
                           f"{prev_head[:12]} ({', '.join(t['id'] for t in found)}); pass `thread` (or a "
                           "distinguishing change_id) to say which one to continue")
        return found[0] if found else None

    def _mapped_pr(self, t: dict) -> bool:
        """`agent-bus pr` (the human user, or PR_AGENT or PR_WATCH acting for them) continuing or
        finishing a pull request's review-only review that it maps (#151), whoever started it (a
        review the v1 skill started is imported as is)."""
        return (self.agent in (HUMAN, *PR_ACTORS) and bool((t["refs"] or {}).get("review_only"))
                and self.bus._has_table("pr_reviews")
                and self.bus._one("SELECT 1 FROM pr_reviews WHERE thread_id=?", t["id"]) is not None)

    @staticmethod
    def _heads(t: dict) -> list[str]:
        refs = t["refs"] or {}
        return list(refs.get("heads") or [refs.get("head_commit_id")])

    def _previous_review(self, reviewer: str, repo: str, prev_head: str, request: list,
                         review_only: bool | None = None, change_id: str | None = None,
                         thread: str | None = None) -> dict | None:
        """The requester's review thread with this reviewer to continue.

        ``thread`` names it outright (#402), with the checks of the several-reviewer path:
        your review of this repo by this reviewer alone, not cancelled or finished, that has
        seen ``prev_head``.  Otherwise: the one this exact request pinned (a repeat, even if a
        newer thread has since seen ``prev_head``), else the one that has reviewed
        ``prev_head`` at any point (not only as its current head), so a request based on a
        head the thread has since moved past is reported as stale instead of starting a new
        thread.  No guessing between several (#402): two that could take it, or a newer one
        finished with finish_review (which the requester may have meant), are
        REVIEW_AMBIGUOUS, settled by ``thread`` (or a ``change_id`` only one of them has)."""
        if thread is not None:
            t = self.bus.thread(thread)
            refs = t["refs"] or {}
            if (t["kind"] != "review" or t["initiator"] != self.agent or refs.get("repo") != repo
                    or refs.get("reviewer") != reviewer or refs.get("reviewers") or t["status"] == "cancelled"):
                raise ValueError(f"{thread} is not your review of this repo by {reviewer}")
            if refs.get("finished"):
                raise BusError("THREAD_CLOSED", f"{thread} was finished with finish_review; start a new review "
                               "(without `thread` and prev_head_commit_id) to review this change again")
            if prev_head not in self._heads(t):
                raise BusError("REVIEW_STALE", f"{thread} has never been at head {prev_head[:12]}")
            return t
        mine, finished = [], []
        for r in self.bus._all("SELECT id FROM threads WHERE kind='review' AND initiator=? AND repo=?"
                               " ORDER BY created_at DESC", self.agent, repo):
            t = self.bus.thread(r["id"])
            refs = t["refs"] or {}
            if refs.get("reviewer") == reviewer and not refs.get("reviewers") and t["status"] != "cancelled":
                (finished if self._closed(t) else mine).append(t)
        # Among the threads that could take this request (a repeat or a lineage), the mode it
        # names, before a repeat is preferred (#145).
        mine = [t for t in mine if self._pinned_request(t) == request or prev_head in self._heads(t)]
        mine = self._prefer_mode(mine, review_only)
        exact = self._pick_mode([t for t in mine if self._pinned_request(t) == request], review_only, prev_head)
        if len(exact) > 1:
            # Reviews pinned to the same request (a follow-up named by `thread` can make two):
            # a repeat picks by its label too, and never guesses (#402).
            exact = self._by_label(exact, change_id) or exact
            if len(exact) > 1:
                self._ambiguous(reviewer, prev_head, exact, [])
        if exact:
            # A fresh review that named this previous head without any lineage is pinned to
            # this request but never saw prev_head: its repeat is the fresh path's.
            return exact[0] if prev_head in self._heads(exact[0]) else None
        lineage = self._pick_mode([t for t in mine if prev_head in self._heads(t)], review_only, prev_head)
        if not lineage:
            return None
        ended = [t for t in finished if prev_head in self._heads(t) and not self._other_mode(t, review_only)]
        if change_id is not None:
            # The label is the strongest signal: reviews with it, else unlabelled ones.  A
            # finished review is weighed with the others, so its label can't be hidden by an
            # unrelated one's.
            lab = [t for t in lineage if (t["refs"] or {}).get("change_id") == change_id]
            if lab:
                lineage = lab
                ended = [t for t in ended if (t["refs"] or {}).get("change_id") == change_id]
            elif any((t["refs"] or {}).get("change_id") == change_id for t in ended):
                return None  # only a finished review has the label: a new review, as for any finished one
            else:
                unl = [t for t in lineage if (t["refs"] or {}).get("change_id") is None]
                if unl:
                    lineage = unl
                    ended = [t for t in ended if (t["refs"] or {}).get("change_id") is None]
        # A finished review of that head newer than the one that would take the request: the
        # requester may have meant it (#402).  Older ones are history.
        ended = [t for t in ended if (t["created_at"], t["id"]) > (lineage[0]["created_at"], lineage[0]["id"])]
        if len(lineage) > 1 or ended:
            self._ambiguous(reviewer, prev_head, lineage, ended)
        return lineage[0]

    @staticmethod
    def _by_label(ts: list[dict], change_id: str | None) -> list[dict]:
        """Of ``ts``, those labelled ``change_id``, else the unlabelled ones (none without one)."""
        if change_id is None:
            return []
        return ([t for t in ts if (t["refs"] or {}).get("change_id") == change_id]
                or [t for t in ts if (t["refs"] or {}).get("change_id") is None])

    @staticmethod
    def _ambiguous(reviewer: str, prev_head: str, live: list[dict], ended: list[dict]) -> None:
        """REVIEW_AMBIGUOUS for a single reviewer's follow-up (#402), the finished reviews marked."""
        ids = [t["id"] for t in live] + [f"{t['id']} (finished)" for t in ended]
        raise BusError("REVIEW_AMBIGUOUS", f"several of your reviews by {reviewer} have been at head "
                       f"{prev_head[:12]} ({', '.join(ids)}); pass `thread` (or a distinguishing change_id) "
                       "to say which one to continue, or, to review the change again after a finished one, "
                       "start a new review (without prev_head_commit_id)")

    @joins
    def finish_review(self, thread: str, reason: str, accepted_risk: list[str] | None = None) -> dict:
        """End a review without every required reviewer's approval (#145): the initiator (or the
        human user) has what it needs, say from a review-only review of someone else's change.
        The thread is resolved, with a record of who finished it, why, and the blocking findings
        and unreviewed reviewers it left open, so it can be debriefed.  Nothing may be running.
        ``accepted_risk`` (#393): ids of blocking findings open at the current head that are left
        open on purpose, the risk accepted by whoever finishes it; recorded apart from the other
        open findings.  It is no approval (settled with codex in t-5b231a)."""
        if accepted_risk is not None and (not isinstance(accepted_risk, list)
                                          or not all(isinstance(i, str) for i in accepted_risk)):
            raise ValueError("accepted_risk must be a list of finding ids, such as [\"codex-2\"]")
        accepted = list(dict.fromkeys(i.strip() for i in accepted_risk or []))
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason is required: say why the review ends without every approval")
        if len(reason) > MAX_TESTING_NOTE:
            raise ValueError(f"reason must be at most {MAX_TESTING_NOTE} characters")
        reason = " ".join(reason.split())
        t = self.bus.thread(thread)
        if t["kind"] != "review":
            raise ValueError(f"{thread} is a {t['kind']} thread; only reviews can be finished")
        if self.agent not in (t["initiator"], HUMAN) and not self._mapped_pr(t):
            raise BusError("NOT_INITIATOR", "only the review's initiator (or the human user) can finish it")
        self.bus.reap()
        with self.bus.tx():
            t = self.bus.thread(thread)  # decided again inside the transaction
            refs = t["refs"] or {}
            if refs.get("finished"):
                raise BusError("THREAD_CLOSED", f"{thread} is already finished; debrief it or read its history")
            if t["status"] == "cancelled":
                raise BusError("THREAD_CANCELLED", f"{thread} was cancelled")
            if t["status"] == "resolved":
                raise BusError("THREAD_CLOSED", f"{thread} is already resolved: every required reviewer approved")
            if self.bus.active_job(thread):
                raise BusError("THREAD_BUSY", f"{thread} has a pass running; wait for its verdict, then finish it "
                               "(or ask the human user to cancel it)")
            st = self.bus.review_standings(thread)
            if st["complete"]:
                if accepted:
                    raise ValueError(f"{thread} has no open blocking findings (every required reviewer approved): "
                                     "leave out accepted_risk")
                # Every approval is in (a worker died before resolving it): it is simply approved.
                self._finish_complete(t, refs.get("head_commit_id") or "")
            else:
                self._record_finish(t, st, reason, accepted)
            if self.agent in (HUMAN, *PR_ACTORS):  # in the same transaction, on either path (#108)
                self.bus.record_human_action(thread, detail={"finish": reason, "actor": self.agent})
        keep.sweep(self.bus, thread)
        t = self.bus.thread(thread)
        return {"thread": thread_summary(t), **self.review_state(t),
                "next": f"Call debrief(\"{thread}\") to ask the reviewers what got in their way."}

    @joins
    def finish_discussion(self, thread: str, reason: str) -> dict:
        """Close a discussion that ended without consensus (#409): its initiator (or the human
        user) has settled the question some other way, or moved on.  Only a ``needs_human``
        discussion can be closed, with nothing queued or running on it.  It becomes ``resolved``
        with no ``final_proposal`` (that stays for unanimous agreement) and a ``finished`` record
        (who, why, when, the round and who backed what), so it leaves the human's "needs you"
        list but stays in ``threads --all`` and ``history``, and can be debriefed.  Cancel
        stays the human's (settled with codex in t-48b39e)."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason is required: say how the question was settled, or why it was dropped")
        if len(reason) > MAX_TESTING_NOTE:
            raise ValueError(f"reason must be at most {MAX_TESTING_NOTE} characters")
        reason = " ".join(reason.split())
        self.bus.expire_discussion(thread)  # an overdue open discussion is parked first (#74)
        t = self.bus.thread(thread)
        if t["kind"] != "discussion":
            raise ValueError(f"{thread} is a {t['kind']} thread; only discussions can be closed with "
                             "finish_discussion" + (" (use finish_review)" if t["kind"] == "review" else ""))
        if self.agent not in (t["initiator"], HUMAN):
            raise BusError("NOT_INITIATOR", "only the discussion's initiator (or the human user) can finish it")
        self.bus.reap()
        with self.bus.tx():
            t = self.bus.thread(thread)  # decided again inside the transaction
            if t["status"] == "cancelled":
                raise BusError("THREAD_CANCELLED", f"{thread} was cancelled")
            if t["status"] == "resolved":
                raise BusError("THREAD_CLOSED", f"{thread} is already resolved"
                               + (" (finished without consensus)" if (t["refs"] or {}).get("finished")
                                  else f" on {t['final_proposal']}"))
            if t["status"] != "needs_human":
                raise BusError("THREAD_BUSY", f"{thread} is still open: only a discussion that ended without "
                               "consensus (needs_human) can be finished; wait for it to end")
            if self.bus._one("SELECT 1 FROM jobs WHERE thread_id=? AND status IN ('queued','running')", thread):
                raise BusError("THREAD_BUSY", f"{thread} has a job queued or running (a debrief, or a round a "
                               "resume started); wait for it, then finish it")
            d = self.bus.dissent(thread)
            finished = {"by": self.agent, "reason": reason, "round": t["round"],
                        "backing": d["backing"], "at": round(time.time())}
            note = provenance.peer_note(self.bus.human_provenance) if self.agent == HUMAN else ""
            if note:  # the marker a flagged human message gets (#108), never the provenance itself
                finished["reason_provenance"] = note
            autoresume.forget(self.bus, thread)  # closed: no automatic resume either
            if not self.bus.transition(thread, "resolved", frm=("needs_human",)):
                raise BusError("THREAD_BUSY", f"{thread} changed while it was being finished; check it again")
            self.bus.set_thread(thread, refs=json.dumps({**(t["refs"] or {}), "finished": finished}))
            by = "the human user" if self.agent == HUMAN else self.agent
            self.bus.post(thread, SYSTEM, f"Discussion {finished_line({**finished, 'by': by})}.\n"
                          "It is resolved now and can be debriefed.", kind="status",
                          recipient=None if t["initiator"] in (HUMAN, self.agent) else t["initiator"])
            if self.agent == HUMAN:
                self.bus.record_human_action(thread, detail={"finish": reason, "actor": self.agent})
        t = self.bus.thread(thread)
        return {"thread": thread_summary(t),
                "next": f"Call debrief(\"{thread}\") to ask the peers what got in their way, if it helps."}

    def _record_finish(self, t: dict, st: dict, reason: str, accepted: list[str] = ()) -> None:
        """Resolve ``t`` as finished without every approval (#145), inside the caller's
        transaction: the record (who, why, the head, the blocking findings and reviewers left
        open, those of them whose risk the finisher accepts, and which wait on another change) and
        its notice.  An ``accepted`` id that isn't open at the head is refused, before anything
        changes."""
        thread, refs = t["id"], t["refs"] or {}
        # Each reviewer's blocking findings from its latest verdict, unless it has approved the
        # current head since: the ids confirmed at this head, and a count of those left
        # unsettled at an earlier one (a reviewer that hadn't reached the new head yet), which
        # on a long review-only review can be many (#154).
        left, earlier, waits = [], 0, []
        for r, state in st["reviewers"].items():
            verdict = self.bus.last_verdict(thread, r)
            if state["state"] == "approved" or verdict is None or verdict["data"].get("verdict") != "request_changes":
                continue
            found = [f for f in (verdict["data"].get("findings") or [])
                     if isinstance(f, dict) and f.get("id") and worker.blocks(f)]
            if state["state"] == "changes_requested":
                left += [f["id"] for f in found]
                # Ids only (codex-1): which change is the reviewer's text, in its verdict.
                waits += [f["id"] for f in found if isinstance(f.get("depends_on"), str) and f["depends_on"]]
            else:
                earlier += len(found)
        unknown = [i for i in accepted if i not in left]
        if unknown:
            raise ValueError(f"accepted_risk names {', '.join(unknown)}, not a blocking finding open at head "
                             f"{str(refs.get('head_commit_id'))[:12]}"
                             + (f" (open there: {', '.join(left)})" if left else " (none is open there)"))
        finished = {"by": self.agent, "reason": reason, "head_commit_id": refs.get("head_commit_id"),
                    "open_findings": [i for i in left if i not in accepted],
                    **({"accepted_risk": list(accepted)} if accepted else {}),
                    **({"waiting_on": waits} if waits else {}),
                    "earlier_unsettled": earlier, "approved": st["approved"],
                    "changes_requested": st["changes_requested"], "pending": st["pending"],
                    "at": round(time.time())}
        note = provenance.peer_note(self.bus.human_provenance) if self.agent == HUMAN else ""
        if note:  # the marker a flagged human message gets (#108), never the provenance itself
            finished["reason_provenance"] = note
        autoresume.forget(self.bus, thread)  # finished: no automatic resume either
        self.bus.set_thread(thread, status="resolved", refs=json.dumps({**refs, "finished": finished}))
        by = "the human user" if self.agent == HUMAN else self.agent
        self.bus.post(thread, SYSTEM, f"Review {finished_line({**finished, 'by': by})}.\n{worker.format_review(st)}\n"
                      "It is resolved now and can be debriefed; a new head needs a new review.", kind="status",
                      recipient=None if t["initiator"] in (HUMAN, self.agent) else t["initiator"])

    @joins
    def debrief(self, thread: str, question: str | None = None, peers: list[str] | None = None) -> dict:
        """Ask a finished review's or discussion's headless peers for feedback, each in its own
        resumed session on the thread, with the same hardening and usage accounting as any turn
        (#91).  Their answers come back as ``debrief`` messages; the thread's status and
        verdicts never change.  One per peer per thread until it is resumed."""
        self.bus.expire_discussion(thread)  # an overdue discussion is finished (#74)
        t = self.bus.thread(thread)
        if t["kind"] not in ("review", "discussion"):
            raise ValueError(f"{thread} is a {t['kind']} thread; only reviews and discussions can be debriefed")
        if self.agent not in (t["initiator"], HUMAN):
            raise BusError("NOT_INITIATOR", "only the thread's initiator (or the human user) can debrief it"
                           + ("; `agent-bus debrief` run from an agent's shell (or any shell whose provenance is "
                              "flagged, such as one with no terminal or with the guard overridden) acts as pr:agent, "
                              "the initiator of the reviews agents run with `agent-bus pr` (#261). Agents: debrief "
                              "your own threads with the debrief MCP tool. Humans: rerun it from your own terminal, "
                              "with no guard override set"
                              if self.agent == PR_AGENT else ""))
        if question is not None and not question.strip():
            raise ValueError("question is empty; leave it out for the default question")
        headless = [p for p in t["participants"] if p != t["initiator"]]
        named = peers is not None
        if named:
            if not peers:
                raise ValueError("peers is empty; leave it out to debrief every peer")
            for p in peers:
                if p not in headless:
                    raise ValueError(f"{p!r} is not a headless peer on {thread} ({', '.join(headless)})")
            if len(set(peers)) != len(peers):
                raise ValueError("a peer is listed twice")
        # The peers run in its checkout, and read the read repos (#118); or in the thread's scratch
        # directory once that checkout is gone (#344).
        gone = self._still_allowed(t, debrief=True)
        self.bus.reap()
        with self.bus.tx():
            t = self.bus.thread(thread)  # decided again inside the transaction
            # A cancelled thread too, for the peers that finished a turn there (#145): they have
            # a session that remembers it.
            turned = self._finished_turns(t, headless) if t["status"] == "cancelled" else set(headless)
            if t["status"] not in ("resolved", "needs_human", "cancelled") or not turned:
                raise BusError("THREAD_NOT_FINISHED", self._not_finished(t))
            if self.bus.active_job(thread):
                raise BusError("THREAD_BUSY", f"{thread} has a job running; wait for it to finish")
            done = self._debriefed(t)
            chosen, skipped = [], {}
            for p in (peers if named else headless):
                why = None
                if p in done:
                    why = ("DEBRIEF_USED", f"{p} has already given its debrief on {thread} (one per peer, until the "
                           "thread is resumed)")
                elif self.bus.peer_session(thread, p) is None:
                    why = ("NO_SESSION", f"{p} has no stored session on {thread} to resume, and a fresh session "
                           "would not remember the thread")
                elif p not in turned:
                    why = ("NO_SESSION", f"{p} finished no turn on {thread} before it was cancelled, so it has "
                           "nothing to debrief")
                else:
                    try:
                        self.config.require_available(p, "peer")
                    except ValueError as e:  # no longer configured
                        why = ("AGENT_UNAVAILABLE", str(e))
                    except BusError as e:
                        why = (e.code, e.message)
                    if why is None and gone and not self._resumes_elsewhere(p):
                        why = ("DEBRIEF_UNAVAILABLE",
                               f"{p}'s harness isn't known to resume a session outside the directory it ran in, "
                               f"and {t['repo']}, the checkout {thread} ran in, is gone. To debrief {p}, recreate "
                               "that checkout at the same path (e.g. `jj workspace add` or `git worktree add`)")
                    if why is None:
                        block = self._quota_block(p, ((t["refs"] or {}).get("peer_settings") or {}).get(p))
                        if block:
                            why = (quota.code(block), quota.message(p, "peer", block, self.config))
                if why and named:
                    raise BusError(*why)
                if why:
                    skipped[p] = why
                else:
                    chosen.append(p)
            if not chosen:
                codes = {c for c, _ in skipped.values()}
                raise BusError(next(iter(codes)) if len(codes) == 1 else "DEBRIEF_UNAVAILABLE",
                               "no peer can be debriefed: " + " ".join(m + "." for _, m in skipped.values()))
            params = {"peers": chosen, "question": question.strip() if question else None, "asker": self.agent}
            job, created = self.bus.create_job(thread, "debrief", params, None)
            if self.agent in (HUMAN, *PR_ACTORS):  # before its worker starts, which reads it (#108)
                self.bus.record_human_action(thread, detail={"job": job["id"], "peers": chosen, "actor": self.agent})
        if created:
            worker.launch(self.bus, job["id"])
        res: dict[str, Any] = {"thread": thread_summary(self.bus.thread(thread)), "job": self._job_info(job, created),
                               "peers": chosen}
        if skipped:
            res["skipped_peers"] = {p: m for p, (_, m) in skipped.items()}
        res["next"] = (f"Call wait(\"{thread}\") for the replies (kind \"debrief\"); they don't change the "
                       "thread's status or verdicts.")
        return res

    def _finished_turns(self, t: dict, peers: list[str]) -> set[str]:
        """The peers that finished a turn on ``t``: a worker posted that turn's outcome there (a
        verdict, a proposal or vote, a debrief), not just a note sent under the peer's name."""
        return {r["sender"] for r in self.bus._all(
            "SELECT DISTINCT sender FROM messages WHERE thread_id=? AND session_id LIKE 'job:%'"
            " AND kind IN ('review_verdict','proposal','vote','debrief')", t["id"]) if r["sender"] in peers}

    @staticmethod
    def _not_finished(t: dict) -> str:
        """THREAD_NOT_FINISHED's message: why ``t`` can't be debriefed yet, and how it gets
        there (#145)."""
        tid, head = t["id"], f"{t['id']} is {t['status']}"
        if t["status"] == "cancelled":
            return (f"{head} and no peer finished a turn on it before that, so none has anything to debrief")
        if t["kind"] == "review":
            return (f"{head}: only a resolved, needs_human or cancelled thread can be debriefed. A review that "
                    "asked for changes stays open until every required reviewer approves; to end it now, call "
                    f"finish_review(\"{tid}\", reason) (the human user: `agent-bus finish {tid} --reason ...`) "
                    "once no pass is running, then debrief it")
        return (f"{head}: only a resolved, needs_human or cancelled thread can be debriefed. A discussion "
                "finishes when every participant agrees on a proposal (resolved) or when it runs out of rounds "
                "or passes its deadline (needs_human): wait for that, or ask the human user to cancel it")

    def _debriefed(self, t: dict) -> set[str]:
        """Peers whose debrief on ``t`` already counts: an answer since the thread was
        last resumed by hand.  A debrief that got no answer can be asked for again."""
        after = int((t["refs"] or {}).get("debrief_after") or 0)
        return {r["sender"] for r in self.bus._all("SELECT DISTINCT sender FROM messages WHERE thread_id=?"
                                                   " AND kind='debrief' AND id>?", t["id"], after)}

    @joins
    def resume(self, thread: str, extra_rounds: int = 2) -> dict:
        """Lift the turn cap, give a stalled discussion more rounds, or retry a review's failed
        pass: for the thread's initiator, the human user, or `agent-bus pr` on a review it maps.
        A thread the human cancelled is theirs alone to reopen."""
        if self.agent != HUMAN and not 1 <= extra_rounds <= 10:
            raise ValueError("rounds must be from 1 to 10")
        # A discussion with peers on other machines (#18): each machine is asked first, outside
        # the transaction, so a host that is still away fails the resume instead of the round.
        before = self.bus.thread(thread)
        self._may_resume(before)
        if before["kind"] == "discussion" and before["status"] != "resolved":
            self._admit_remote([p for p in before["participants"] if p != before["initiator"]],
                               (before["refs"] or {}).get("peer_settings"))
        elif before["kind"] == "review" and before["status"] != "resolved":
            # A review's reviewers on other machines too (stage 2).
            refs = before["refs"] or {}
            self._admit_remote(refs.get("reviewers") or [refs.get("reviewer")], refs.get("peer_settings"),
                               review=True, reads=bool(refs.get("read_repos") or refs.get("upstream_sources")))
        # One transaction from reading the thread to reopening it, so an automatic resume
        # (or its worker) can't change it in between; the worker starts after the commit.
        self._launch_later = []
        try:
            with self.bus.tx():
                res = self._resume(thread, extra_rounds)
                if self.agent in (HUMAN, *PR_ACTORS):  # #108
                    who = {} if self.agent == HUMAN else {"actor": self.agent}
                    self.bus.record_human_action(thread, detail={"rounds": extra_rounds, **who})
            launches = self._launch_later
        finally:
            self._launch_later = None
        for job in launches:
            if job["created"]:
                worker.launch(self.bus, job["id"])
        if res.get("job"):
            res["next"] = f"Call wait(\"{thread}\") for what comes of it."
        elif self.bus.active_job(thread):  # a pass that was already on its way
            res["next"] = f"A pass is already on its way: call wait(\"{thread}\") for its verdict."
        elif res["thread"]["kind"] == "review" and res["thread"]["status"] == "open":
            res["next"] = "No pass was started: request_review again with the next head to continue."
        return res

    def _may_resume(self, t: dict) -> None:
        """Whether this caller may resume ``t`` (decided again inside the transaction)."""
        if self.agent == HUMAN:
            return
        if self.agent != t["initiator"] and not self._mapped_pr(t):
            raise BusError("NOT_INITIATOR", "only the thread's initiator (or the human user) can resume it"
                           + ("; `agent-bus resume` run from an agent's shell acts as pr:agent, for the reviews run "
                              "with `agent-bus pr`. Agents: resume your own threads with the resume MCP tool. "
                              "Humans: run it from your own terminal" if self.agent == PR_AGENT else ""))
        if t["status"] == "cancelled":
            raise BusError("THREAD_CANCELLED", f"{t['id']} was cancelled; only the human user can reopen it "
                                               f"(`agent-bus resume {t['id']}`)")

    def _resume(self, thread: str, extra_rounds: int) -> dict:
        t = self.bus.thread(thread)
        self._may_resume(t)
        self._no_change_reopen(t)
        if t["status"] in ("resolved",):
            raise BusError("THREAD_CLOSED", "thread is already resolved")
        if (t["refs"] or {}).get("finished"):
            raise BusError("THREAD_CLOSED", f"{thread} was finished with finish_review; a new head needs a new review")
        job = self.bus.active_job(thread)
        if job and job["kind"] == "debrief":
            # Its job would stand in for the resumed thread's own (one job per thread).
            raise BusError("THREAD_BUSY", f"a debrief of {thread} is running; resume it once that has finished")
        if job and job["status"] == "running" and t["kind"] == "discussion" and (overdue(t) or t["status"] != "open"):
            # A live worker is finishing past the deadline, or has parked the thread and not
            # yet exited: a resume now would let its turn or notice land in the new window,
            # and the new job would be deduplicated against the old one (#74).  A queued job
            # that never started is what a resume relaunches, so that one doesn't block.
            raise BusError("THREAD_BUSY", f"{thread}'s worker is still finishing; resume it once that job "
                           "has ended")
        if job and job["status"] == "queued" and t["kind"] == "discussion" and t["deadline"] \
                and t["deadline"] <= time.time():
            # A job that never started before the deadline: its mode (an advance runs at most
            # one round) shouldn't stand in for the resume's own job (#74).
            self.bus.conn.execute("UPDATE jobs SET status='cancelled', error='the discussion deadline passed "
                                  "before it started', updated_at=? WHERE id=? AND status='queued'",
                                  (time.time(), job["id"]))
        # Each peer may be debriefed once more after this resume (#91).
        t = {**t, "refs": {**(t["refs"] or {}), "debrief_after": self.bus.last_message_id(thread)}}
        overrides = (t["refs"] or {}).get("peer_settings") or {}
        peers = self._resume_peers(t)
        # The human is retrying now: forget cached out-of-usage blocks for these peers, so
        # a stale or wrong one doesn't stop the retry.  A real limit is found again.  Other
        # threads share those blocks, so an agent's resume leaves them (``_resume_blocked``).
        cleared = [p for p in peers if quota.clear_for(self.bus, self.config, p, quota.effective_model(
            self.config, p, self.config.peer_settings(p, overrides.get(p))))] if self.agent == HUMAN else []
        # And the format drift that kept peers out of this discussion's rounds: a resume
        # comes once the adapter handles the new format, and a real drift is found again.
        away = sorted(p for p, d in self.bus.peer_drift(thread).items() if d["version"] == unvotable.REMOTE_MARK)
        drifted = [p for p in self.bus.clear_peer_drift(thread) if p not in away]
        if self.agent != HUMAN:
            self._resume_blocked(t, peers, job)
        if t["kind"] == "review":
            # Its reviewers are told when an agent, not whoever asked for the pass, restarted it.
            t["refs"].pop("resumed_by", None)
            if self.agent not in (HUMAN, t["refs"].get("requested_by") or t["initiator"]):
                t["refs"]["resumed_by"] = self.agent
        # This resume replaces any automatic one, and restarts the count of those.
        autoresume.forget(self.bus, thread)
        by = "the human user" if self.agent == HUMAN else self.agent
        note = ((f"Resumed by {by} with {extra_rounds} more round(s)."
                 if t["kind"] == "discussion" else f"Resumed by {by}.")
                + (f" It allows {self.config.review_followup_budget} more follow-up request(s); request review "
                   "again to continue." if self._over_budget(t, resuming=True) else "")
                + (f" Cleared out-of-usage state for {', '.join(cleared)}." if cleared else "")
                + (f" Cleared format-drift state for {', '.join(drifted)}." if drifted else "")
                + (f" {', '.join(away)} can be reached again." if away else ""))
        return self._reopen(t, extra_rounds, note, auto_resumes=0, key=f"{time.time():.0f}")

    def _resume_blocked(self, t: dict, peers: list[str], job: dict | None) -> None:
        """Refuse an agent's resume that a recorded usage limit would only park again.  Called in
        the resume's transaction, so a refusal also keeps the planned automatic resume."""
        if t["kind"] == "discussion":
            s = unvotable.assess(self.bus, self.config, {**t, "status": "open"})
            if not s.stalemate:  # else the rest may settle it, or the initiator by its vote
                return
            code, why = unvotable.code(s.stuck), unvotable.explain(s.stuck, t["id"], self.config, self.agent)
        else:
            if not peers or job or self._over_budget(t, resuming=True) or self._review_settled(t):
                return  # no reviewer runs
            p = self._resume_reviewer(t) if (t["refs"] or {}).get("reviewers") else peers[0]
            block = quota.thread_block(self.bus, self.config, t, p) if p else None
            if not block:
                return
            code, why = quota.code(block), quota.message(p, "reviewer", block, self.config)
        raise BusError(code, f"{why} An agent's resume leaves that record in place; the human user's "
                             f"`agent-bus resume {t['id']}`, from their own terminal, clears it and retries now.")

    def _resume_reviewer(self, t: dict) -> str | None:
        """The reviewer a resumed several-reviewer review runs first, as Worker.run_review_rounds
        picks it, or None when it runs none (its next head is awaited, say)."""
        reviewer = t["refs"]["reviewer"]
        state = self.bus.review_standings(t["id"])["reviewers"][reviewer]["state"]
        if state not in ("approved", "changes_requested") or self._pushback_pending(t):
            return reviewer
        return worker.handoff(self.bus, t["id"], reviewer, state, bool(t["refs"].get("review_only")))

    def auto_resume(self, thread: str, park_id: str, agents: list[str], extra_rounds: int = 2) -> dict:
        """Resume a thread parked only because ``agents`` ran out of usage, now that their
        blocks have expired (see autoresume.resume_one, which calls this inside the
        transaction that claims the planned resume)."""
        t = self.bus.thread(thread)
        self._resume_peers(t)  # each must still be available
        self._still_allowed(t)  # and its repos still allow-listed
        n = int((t["refs"] or {}).get("auto_resumes") or 0) + 1
        note = (f"Resumed automatically: the usage limit that stopped {', '.join(agents)} has reset "
                f"(automatic resume {n} of {self.config.auto_resume_max}"
                + (f", with {extra_rounds} more round(s))." if t["kind"] == "discussion" else ")."))
        # The caller starts the worker once its transaction has committed the job.
        self._launch_later = []
        try:
            self._reopen(t, extra_rounds, note, auto_resumes=n, key=f"auto:{park_id}")
            return self._launch_later[0] if self._launch_later else {}
        finally:
            self._launch_later = None

    def _resume_peers(self, t: dict) -> list[str]:
        """The headless peers or reviewers a resume of ``t`` would run (each must be available)."""
        if t["kind"] == "discussion":
            peers = [p for p in t["participants"] if p != t["initiator"]]
        elif (t["refs"] or {}).get("reviewers"):
            # A complete review only needs resolving, which runs no reviewer.
            peers = [] if self.bus.review_standings(t["id"])["complete"] else list(t["refs"]["reviewers"])
        elif self.bus.review_standings(t["id"])["complete"]:
            peers = []  # approved: a resume only resolves it (#143)
        else:
            peers = [r for r in [(t["refs"] or {}).get("reviewer")] if r]
        for p in peers:
            self.config.require_available(p, "peer" if t["kind"] == "discussion" else "reviewer")
        return peers

    @staticmethod
    def _no_change_reopen(t: dict) -> None:
        """A change thread (#17 stage 2) is never reopened by a resume (codex-3 on #376): a cancel
        is final (its workspace is gone, its refs may be pruned, and the open-change limit counted
        it closed), and one parked for the human goes on with `agent-bus change revise`, which
        takes a parked thread and checks the change's own limits."""
        if t["kind"] != "change":
            return
        if t["status"] in ("cancelled", "resolved"):
            raise BusError("THREAD_CLOSED", f"{t['id']} is a {t['status']} change thread, which stays closed: start a "
                                            "new change (`agent-bus change start`)")
        raise BusError("BAD_REQUEST", f"{t['id']} is a change thread: go on with `agent-bus change revise {t['id']}` "
                                      "(instructions on stdin), which also takes a thread that waits for you")

    def _reopen(self, t: dict, extra_rounds: int, note: str, auto_resumes: int, key: str) -> dict:
        thread = t["id"]
        self._no_change_reopen(t)  # the automatic resume too
        fields: dict[str, Any] = {"status": "open"}
        count = self.bus.agent_messages(thread)
        fields["max_messages"] = max(t["max_messages"], count + self.config.max_messages)
        if t["kind"] == "discussion":
            fields["max_rounds"] = max(t["max_rounds"], t["round"]) + extra_rounds
            fields["deadline"] = time.time() + self.config.deadline_minutes * 60
        parked = self._over_budget(t, resuming=True)
        if t["refs"] is not None or auto_resumes:
            refs = {**(t["refs"] or {}), "auto_resumes": auto_resumes}
            refs.pop("retryable", None)  # a resume is the retry (#154)
            if parked:
                # Over its follow-up limit (#71): allow another budget's worth of follow-ups,
                # then wait for the author's next request (no reviewer reruns on the same head).
                refs.pop("budget_parked", None)
                refs["followup_limit"] = review_progress(t)["follow_ups"] + self.config.review_followup_budget
            if t["kind"] == "review" and not refs.get("reviewers") and self._revision_pass(t) is None:
                # A round #59 left without a pass: its reviewer's session may never have seen
                # the previous head, so the retry gets the full diff.
                refs["full_diff"] = True
            fields["refs"] = json.dumps(refs)
        self.bus.set_thread(thread, **fields)
        res: dict[str, Any] = {}
        if t["kind"] == "discussion":
            res["job"] = self._dispatch(thread, "discussion", {"mode": "start_later"}, f"{thread}:resume:{key}")
        elif t["kind"] == "review" and not parked and not self.bus.active_job(thread) \
                and not self._review_settled(t):
            res["job"] = self._dispatch(thread, "review", {"mode": "retry", "round": t["round"]},
                                        f"{thread}:retry:{key}")
        # After the job lookups, whose reaping may post an older job's notice: this one is last.
        self.bus.post(thread, SYSTEM, note, kind="status")
        if t["kind"] == "review" and not (t["refs"] or {}).get("reviewers") and not res.get("job") \
                and not self.bus.active_job(thread) and self.bus.review_standings(thread)["complete"]:
            # Its reviewer approved, but the worker exited before resolving it (#143).
            self._finish_complete(t, (t["refs"] or {}).get("head_commit_id") or "")
        res["thread"] = thread_summary(self.bus.thread(thread))
        return res

    def _review_settled(self, t: dict) -> bool:
        """Nothing for a retry to do: the single pass has its verdict on the current head."""
        if (t["refs"] or {}).get("reviewers"):
            # Always worth a job: it runs a missing round, hands an approval on, or (if a
            # worker died before doing so) resolves a complete review and posts the outcome.
            return False
        return self._has_verdict_for_head(t)

    def _pass_gave_verdict(self, t: dict, job: dict) -> bool:
        """Whether ``job``, the current revision's pass, is over with a verdict to push back on:
        done, or failed (or cancelled) after posting its verdict on the current head (#146)."""
        return job["status"] == "done" or (job["status"] not in ("queued", "running")
                                           and self._has_verdict_for_head(t))

    def _has_verdict_for_head(self, t: dict) -> bool:
        """A verdict on the current head in the current round (a thread can return to a head
        an earlier round reviewed; that verdict isn't this round's)."""
        head = (t["refs"] or {}).get("head_commit_id")
        return any(m["kind"] == "review_verdict" and m["data"].get("head_commit_id") == head
                   and m["round"] == t["round"] for m in self.bus.history(t["id"])["messages"])

    def cancel(self, thread: str) -> dict:
        if self.agent != HUMAN:
            raise BusError("HUMAN_ONLY", "only the human user can cancel a thread")
        pids = self.bus.cancel_thread(thread)  # recorded with its provenance there (#108)
        autoresume.forget(self.bus, thread)
        keep.sweep(self.bus, thread)
        killed = []
        for pid in pids:
            try:
                os.killpg(pid, 15)
                killed.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
        return {"thread": thread_summary(self.bus.thread(thread)), "signalled": killed}

    # ------------------------------------------------------------------ helpers

    def _read_repos(self, entries: list | None, repo_path: str | None) -> list[dict] | None:
        """Check and pin a request's ``read_repos`` (#118): other allow-listed repositories its
        peers may read, as read-only copies of one commit each.  An entry is a path, or
        ``path@rev`` (the whole entry is taken as a path when it is a directory, else the
        longest part before an ``@`` that is one, so a path may hold ``@`` and a jj revision
        such as ``@-`` works too).  Without a rev, the checked-out commit (jj's ``@``, git's
        ``HEAD``).  Each rev is resolved now, once, to a full commit id: follow-up passes,
        resumes and debriefs read that same tree.  None when there are none."""
        if entries is None:
            return None
        if not isinstance(entries, list) or not all(isinstance(e, str) and e.strip() for e in entries):
            raise ValueError("read_repos must be a list of repository paths, each optionally `path@rev`")
        if len(entries) > snapshot.MAX_READ_REPOS:
            raise ValueError(f"{len(entries)} read_repos; at most {snapshot.MAX_READ_REPOS} are allowed")
        out: list[dict] = []
        for entry in entries:
            path, rev = entry, None
            if not os.path.isdir(os.path.expanduser(entry)):
                cuts = [i for i, c in enumerate(entry) if c == "@" and os.path.isdir(os.path.expanduser(entry[:i]))]
                if not cuts:
                    raise ValueError(f"read_repos entry {entry!r} is not a directory (or `directory@rev`)")
                path, rev = entry[:cuts[-1]], entry[cuts[-1] + 1:]
                if not rev or rev.startswith("-") or any(c in rev for c in "\0\n\r"):
                    raise ValueError(f"read_repos entry {entry!r} has no usable revision after its `@`")
            root = self._allowed_repo(path)
            for other in ([repo_path] if repo_path else []) + [r["repo"] for r in out]:
                if cfg._within(root, other) or cfg._within(other, root):
                    which = "the thread's own repo" if other == repo_path else "another read_repos entry"
                    raise ValueError(f"read_repos entry {entry!r} ({root}) is, contains or is inside {which} "
                                     f"({other}); list each other repository once")
            state, ids = snapshot.resolve_rev(root, rev)
            shown = rev or "its checked-out commit"
            if state == "ambiguous":
                raise BusError("REVISION_AMBIGUOUS", f"{shown} names more than one commit in {root} "
                               f"({', '.join(i[:12] for i in ids[:5])}); pass one commit: {FULL_ID_HINT}")
            if state == "partial_clone":
                raise ValueError(f"read_repos entry {entry!r}: {root} may be a partial clone, whose missing "
                                 "objects git would fetch from its remote; agent-bus reads only complete clones")
            if state != "found":
                raise BusError("REVISION_NOT_FOUND", f"could not resolve {shown} to a commit in {root} "
                               f"(read_repos entry {entry!r}); nothing was created")
            out.append({"repo": root, "rev": rev or "", "commit_id": ids[0]})
        return out or None

    def _upstream(self, entries: list | None, repo_path: str | None, read: list | None) -> list[dict] | None:
        """Check a request's ``upstream_sources`` (#300; see upstream.parse): GitHub files at a
        full commit id, which the worker fetches for the peers.  Refused when the thread's repo
        or a read repo turns web search off: the fetch reaches the network for them."""
        files = upstream.parse(entries)
        if files:
            off = [r for r in (repo_path, *(x["repo"] for x in read or [])) if r and not self.config.repo_web_search(r)]
            if off:
                raise ValueError(f"upstream_sources are fetched from the web, which agent-bus's config turns off for "
                                 f"{off[0]}; paste the lines you need in evidence instead")
        return files

    @staticmethod
    def _no_followup_read(t: dict, read: list | None, upstream_files: list | None = None) -> None:
        """``read_repos`` are pinned when a thread starts (#118), like its evidence; so are
        ``upstream_sources`` (#300)."""
        if upstream_files:
            raise ValueError(f"upstream_sources attach only to a new review; {t['id']} keeps the ones it started "
                             "with. Leave upstream_sources out of a follow-up, or start a new review (a request "
                             "without prev_head_commit_id)")
        if read:
            raise ValueError(f"read_repos attach only to a new review; {t['id']} keeps the ones it started with "
                             "(pinned to their commits then). Leave read_repos out of a follow-up, or start a new "
                             "review (a request without prev_head_commit_id)")

    @staticmethod
    def _same_read(t: dict, read: list | None, upstream_files: list | None = None) -> None:
        """A repeat of a request is idempotent only with the read_repos its review started with:
        the same repos at the same commits, however the revs were spelled; and the same
        upstream_sources (#300)."""
        if ((t["refs"] or {}).get("upstream_sources") or None) != (upstream_files or None):
            raise ValueError(f"{t['id']} already reviews this request with "
                             f"{'other' if (t['refs'] or {}).get('upstream_sources') else 'no'} upstream_sources, "
                             "and they can't be changed on a review. Repeat the request with the same "
                             "upstream_sources, or start a new review")
        pins = lambda rs: [(r["repo"], r["commit_id"]) for r in rs or []]  # noqa: E731
        if pins((t["refs"] or {}).get("read_repos")) != pins(read):
            raise ValueError(f"{t['id']} already reviews this request with "
                             f"{'other' if (t['refs'] or {}).get('read_repos') else 'no'} read_repos (each pinned "
                             "to a commit when it started), and they can't be changed on a review. Repeat the "
                             "request with the same read_repos at the same commits, or start a new review")

    def _still_allowed(self, t: dict, debrief: bool = False) -> bool:
        """REPO_NOT_ALLOWED unless the thread's repo and its read repos (#118) are all still
        allow-listed.  A read repo's checkout may be gone: its turns then say there is no copy
        of it (codex-5), so only its path is checked.

        ``debrief`` (#344): the thread's own checkout may be gone too (a jj workspace deleted
        once its pull request merged), since a debrief only resumes sessions: then its stored
        path, the repo root it had when the thread started, is checked against the allowlist,
        and True says the peers resume in the thread's scratch directory.  A path that now holds
        something else (a symlink, a file, another repo's directory) is refused, never
        followed."""
        gone = False
        if t["repo"]:
            state = cfg.checkout_state(t["repo"]) if debrief else "present"
            if state == "replaced":
                raise ValueError(f"repo {t['repo']!r} no longer holds the checkout {t['id']} ran in (it is now a "
                                 "symlink, a file, a moved path or a directory inside another repo), so its peers "
                                 "can't be resumed there. Remove it or move it aside: the debrief then resumes them "
                                 "in the thread's scratch directory")
            gone = state == "gone"
            if gone:
                if not self.config.repo_allowed(t["repo"]):
                    raise BusError("REPO_NOT_ALLOWED",
                                   f"{t['repo']} is not in the agent-bus repo allowlist ({cfg.config_path()})")
            else:
                self._allowed_repo(t["repo"])
        for r in (t.get("refs") or {}).get("read_repos") or []:
            if not self.config.repo_allowed(r["repo"]):
                raise BusError("REPO_NOT_ALLOWED",
                               f"{r['repo']} is not in the agent-bus repo allowlist ({cfg.config_path()})")
        return gone

    def _resumes_elsewhere(self, agent: str) -> bool:
        """Whether ``agent``'s harness resumes a session by its id outside the directory it ran
        in (``Adapter.resumes_elsewhere``, #344)."""
        try:
            return ADAPTERS[self.config.harness_of(agent)].resumes_elsewhere
        except (KeyError, ValueError):
            return False

    def _allowed_repo(self, repo: str) -> str:
        if not os.path.isdir(os.path.expanduser(repo)):
            raise ValueError(f"repo {repo!r} is not a directory")
        root = cfg.repo_root(repo)
        if not self.config.repo_allowed(root):
            raise BusError("REPO_NOT_ALLOWED",
                           f"{root} is not in the agent-bus repo allowlist ({cfg.config_path()})")
        return root

    # Set while a caller will start the worker itself, after its transaction commits.
    _launch_later: list | None = None

    def _dispatch(self, thread: str, kind: str, params: dict, dedupe_key: str) -> dict:
        job, created = self.bus.create_job(thread, kind, params, dedupe_key)
        if self._launch_later is not None:
            self._launch_later.append({"id": job["id"], "created": created})
        elif created:
            worker.launch(self.bus, job["id"])
        return self._job_info(job, created)

    @staticmethod
    def _job_info(job: dict, created: bool) -> dict:
        return {"id": job["id"], "thread": job["thread_id"], "status": job["status"],
                **({} if created else {"deduplicated": True})}
