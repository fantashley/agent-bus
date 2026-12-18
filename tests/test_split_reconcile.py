"""#234 item 1: a discussion whose last round ends with every participant agreeing with some
proposal, but split across them, gets one vote-only reconcile turn before needs_human."""

import json
import threading
import time

import pytest

from agent_bus import prompts, unvotable
from agent_bus.db import HUMAN
from agent_bus.peers import TurnResult
from agent_bus.service import Service
from agent_bus.worker import Worker


def vote(on, stance="agree", reasons="same substance"):
    return json.dumps({"action": "vote", "on": on, "stance": stance, "reasons": reasons})


def crossed(bus, max_rounds=3):
    """The thread from #234: claude (the initiator, now absent) and codex back P5, while
    antigravity, P5's author, voted for claude's near-identical P4."""
    sid = bus.register_session("claude")
    claude = Service(bus, "claude", sid)
    tid = claude.start_discussion("Which design?", peers=["codex", "antigravity"],
                                  max_rounds=max_rounds)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))  # the start job ran
    for sender in ("claude", "codex", "antigravity"):
        bus.post(tid, sender, f"{sender}'s first idea", kind="proposal")
    bus.set_thread(tid, round=2, blind=0)
    bus.post(tid, "claude", "synthesis of P1-P3", kind="proposal")  # P4
    bus.post(tid, "antigravity", "synthesis of P1-P3, nearly the same", kind="proposal")  # P5
    bus.set_thread(tid, round=max_rounds)
    bus.post(tid, "antigravity", "", kind="vote", data={"on": "P4", "stance": "agree"})
    bus.post(tid, "claude", "", kind="vote", data={"on": "P5", "stance": "agree"})
    bus.post(tid, "codex", "", kind="vote", data={"on": "P5", "stance": "agree"})
    bus.conn.execute("UPDATE sessions SET last_seen=0 WHERE id=?", (sid,))  # its turn ended
    return claude, tid


def advance(bus, tid, key="advance"):
    """An advance job that finds the last round used: it goes straight to wrap_up."""
    job, _ = bus.create_job(tid, "discussion", {"mode": "advance"}, f"{tid}:{key}")
    assert Worker(bus, job["id"]).run() == 0
    return job


def calls(env):
    return [json.loads(l) for l in env["log"].read_text().splitlines()] if env["log"].exists() else []


def test_crossed_votes_reconcile_on_the_initiators_choice(env, no_spawn, monkeypatch):
    bus = env["bus"]
    _, tid = crossed(bus)
    monkeypatch.setenv("FAKE_REPLY_ANTIGRAVITY", vote("P5"))
    advance(bus, tid)
    t = bus.thread(tid)
    assert t["status"] == "resolved" and t["final_proposal"] == "P5"
    # Inside the last round: neither the round nor the cap moved, and it is recorded once.
    assert (t["round"], t["max_rounds"]) == (3, 3) and t["refs"]["reconciled"] == 3
    # Only the peer off the target took a turn, with the tally and the target in its prompt.
    ran = calls(env)
    assert [c["agent"] for c in ran] == ["antigravity"]
    prompt = ran[0]["prompt"]
    assert "Please vote on P5 (the choice of claude, the initiator)" in prompt
    assert "- antigravity: agree P4" in prompt and "- codex: agree P5" in prompt
    assert "{" + '"action": "propose"' not in prompt
    notice = next(m for m in bus.history(tid)["messages"] if "reconcile turn" in m["body"])
    assert "P4 backed by antigravity" in notice["body"] and "asking antigravity to vote on P5" in notice["body"]
    assert notice["data"]["quiet"]  # #239: nothing for the initiator to do yet, so its wait sleeps on
    # Labelled as the reconcile turn, not a retry of round 3.
    start = next(e for e in bus.events(tid, agent="antigravity") if e["kind"] == "turn_start")
    assert start["text"].startswith("round 3 reconcile") and start["purpose"] == "pass"


def test_still_split_after_reconcile_needs_the_human_and_runs_once(env, no_spawn, monkeypatch):
    bus = env["bus"]
    _, tid = crossed(bus)
    monkeypatch.setenv("FAKE_REPLY_ANTIGRAVITY", vote("P5", "object", "P5 drops the migration step"))
    advance(bus, tid)
    t = bus.thread(tid)
    assert t["status"] == "needs_human"
    last = bus.history(tid)["messages"][-1]["body"]
    assert last.startswith("No unanimous agreement. 2 of 3 participants back P5 (3 rounds used).")
    assert "antigravity objects to P5" in last
    assert len(calls(env)) == 1
    # Reopened (as a resume would, keeping refs) and split again: no second reconcile turn.
    bus.set_thread(tid, status="open")
    bus.post(tid, "antigravity", "", kind="vote", data={"on": "P4", "stance": "agree"})
    advance(bus, tid, key="again")
    assert bus.thread(tid)["status"] == "needs_human" and len(calls(env)) == 1


def test_a_proposal_in_the_reconcile_turn_is_not_counted(env, no_spawn, monkeypatch):
    bus = env["bus"]
    _, tid = crossed(bus)
    propose = json.dumps({"action": "propose", "proposal": "P6, merging P4 and P5", "reasons": "x"})
    monkeypatch.setenv("FAKE_REPLY_ANTIGRAVITY", propose)
    monkeypatch.setenv("FAKE_REPAIR_ANTIGRAVITY", propose)
    advance(bus, tid)
    ran = calls(env)
    assert len(ran) == 2 and "This reconcile turn takes only a\nvote on P5" in ran[1]["prompt"]
    assert '"on": "P5", "stance": "agree"' in ran[1]["prompt"]
    assert [e["text"].split(" ·")[0].removesuffix(" (resumed)") for e in bus.events(tid, agent="antigravity") if e["kind"] == "turn_start"] \
        == ["round 3 reconcile", "round 3 reconcile repair"]
    assert not any(m["kind"] == "proposal" and m["round"] == 3 for m in bus.history(tid)["messages"])
    assert "had no valid vote on P5" in "\n".join(m["body"] for m in bus.history(tid)["messages"])
    assert bus.thread(tid)["status"] == "needs_human"


def plan(bus, tid):
    job, _ = bus.create_job(tid, "discussion", {"mode": "advance"}, f"{tid}:plan:{time.time()}")
    return Worker(bus, job["id"]).reconcile_plan(bus.thread(tid))


def test_when_the_reconcile_turn_does_not_apply(env, no_spawn):
    bus = env["bus"]
    _, tid = crossed(bus)
    assert plan(bus, tid)["movers"] == ["antigravity"]
    bus.set_thread(tid, round=2)  # a round left: the initiator can advance
    assert plan(bus, tid) is None
    max_messages = bus.thread(tid)["max_messages"]
    bus.set_thread(tid, round=3, max_messages=1)  # the message cap is reached
    assert plan(bus, tid) is None
    bus.set_thread(tid, max_messages=max_messages, deadline=time.time() - 1)
    assert plan(bus, tid) is None
    bus.set_thread(tid, deadline=time.time() + 600, refs=json.dumps({"reconciled": 3}))
    assert plan(bus, tid) is None
    bus.set_thread(tid, refs=None)  # a thread from before this change has no marker
    assert plan(bus, tid) is not None
    bus.post(tid, "codex", "", kind="vote", data={"on": "P4", "stance": "object"})
    assert plan(bus, tid) is None  # an objection is a real disagreement


def test_no_reconcile_after_a_blind_only_discussion(env, no_spawn):
    bus = env["bus"]
    tid = Service(bus, HUMAN).start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=1)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.post(tid, "codex", "a", kind="proposal")
    bus.post(tid, "antigravity", "b", kind="proposal")
    assert plan(bus, tid) is None


def test_target_without_an_initiator_vote_or_with_a_stuck_peer(env, no_spawn, monkeypatch):
    bus = env["bus"]
    tid = Service(bus, HUMAN).start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.post(tid, "codex", "a", kind="proposal")
    bus.post(tid, "antigravity", "b", kind="proposal")
    bus.set_thread(tid, round=2, blind=0)
    p = plan(bus, tid)  # a tie, and the human initiator holds no stance: the earliest proposal
    assert (p["target"], p["movers"]) == ("P1", ["antigravity"])
    # A peer that can't vote again leaves its proposal the only reachable consensus.
    monkeypatch.setattr(unvotable, "peers", lambda bus, config, t: {"antigravity": {"why": "format"}})
    p = plan(bus, tid)
    assert (p["target"], p["movers"]) == ("P2", ["codex"]) and "who can't vote again" in p["why"]


@pytest.mark.parametrize("first", ["codex", "antigravity"])
def test_start_job_reconciles_after_its_last_round(env, no_spawn, monkeypatch, first):
    """#252: round 1 runs the peers in parallel, so which proposal is P1 depends on which posts
    first.  Each case fixes that order (the other peer's turn ends only once the first one's
    proposal is posted), and each peer keeps backing its own proposal, whatever its id."""
    bus = env["bus"]
    tid = Service(bus, HUMAN).start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    seen = []
    posted = threading.Event()
    contribute = Worker.contribute

    def contribute_then_signal(self, agent, prompt, **kw):
        try:
            return contribute(self, agent, prompt, **kw)
        finally:
            if agent == first and kw.get("blind"):
                posted.set()

    def turn(self, agent, prompt, **kw):
        seen.append((agent, kw.get("stage")))
        if "round 1, which is blind" in prompt:
            if agent != first:
                assert posted.wait(10)
            text = json.dumps({"action": "propose", "proposal": f"{agent}'s plan", "reasons": "r"})
        elif "turn to settle that split" in prompt:
            text = vote("P1")
        else:  # round 2: each keeps backing its own
            own = next(m["data"]["proposal_id"] for m in bus.history(tid)["messages"]
                       if m["kind"] == "proposal" and m["sender"] == agent)
            text = vote(own)
        return TurnResult(ok=True, text=text, external_id=f"s-{agent}")

    monkeypatch.setattr(Worker, "contribute", contribute_then_signal)
    monkeypatch.setattr(Worker, "turn", turn)
    assert Worker(bus, bus.jobs(tid)[-1]["id"]).run() == 0
    t = bus.thread(tid)
    assert t["status"] == "resolved" and t["final_proposal"] == "P1" and t["round"] == 2
    # A tie with a human initiator targets the earliest proposal: the second poster moves.
    second = "antigravity" if first == "codex" else "codex"
    assert seen[-1] == (second, "reconcile")


def test_prompts():
    assert "Authoring a proposal counts as agreeing with it" in prompts.LATER
    assert "a\nvote replaces your earlier stance" in prompts.LATER
    for line in prompts.REPAIR_VOTE.format(target="P5").splitlines():
        if line.startswith("{"):
            assert json.loads(line)["on"] == "P5"
    text = prompts.RECONCILE.format(round=3, max_rounds=3, since="Thread so far:", transcript="t",
                                    standings="s", participants="a, b", target="P5", why="w")
    assert '"on": "P5"' in text and "{{" not in text and "propose" not in text.split("End your reply")[1]


@pytest.mark.parametrize("target", [None, "P5"])
def test_valid_action_with_a_target(target):
    propose = {"action": "propose", "proposal": "x"}
    assert Worker.valid_action(propose, target=target) is (target is None)
    assert Worker.valid_action({"action": "vote", "on": "P1", "stance": "agree"}, target=target) is (target is None)
    assert Worker.valid_action({"action": "vote", "on": "P5", "stance": "object"}, target=target)


def test_a_vote_on_another_proposal_is_repaired(env, no_spawn, monkeypatch):
    """codex-1: following the repair's example, or voting off the target, mustn't move a stance."""
    bus = env["bus"]
    _, tid = crossed(bus)
    monkeypatch.setenv("FAKE_REPLY_ANTIGRAVITY", vote("P1"))
    monkeypatch.setenv("FAKE_REPAIR_ANTIGRAVITY", vote("P5"))
    advance(bus, tid)
    assert len(calls(env)) == 2
    t = bus.thread(tid)
    assert t["status"] == "resolved" and t["final_proposal"] == "P5"
    assert not any(m["kind"] == "vote" and m["data"]["on"] == "P1" for m in bus.history(tid)["messages"])


def test_reconcile_stops_at_the_message_cap(env, no_spawn, monkeypatch):
    """codex-2: no turn (or repair) whose vote the cap would refuse, and no request for the
    initiator's vote then either."""
    bus = env["bus"]
    sid = bus.register_session("claude")
    claude = Service(bus, "claude", sid)
    tid = claude.start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.post(tid, "claude", "a", kind="proposal")
    bus.post(tid, "codex", "b", kind="proposal")
    bus.post(tid, "antigravity", "c", kind="proposal")
    bus.set_thread(tid, round=2, blind=0)
    bus.conn.execute("UPDATE sessions SET last_seen=0 WHERE id=?", (sid,))
    # Both peers are off claude's P1; one slot left, so only the first may vote.
    bus.set_thread(tid, max_messages=bus.agent_messages(tid) + 1)
    monkeypatch.setenv("FAKE_REPLY_CODEX", vote("P1"))
    monkeypatch.setenv("FAKE_REPLY_ANTIGRAVITY", vote("P1"))
    advance(bus, tid)
    assert [c["agent"] for c in calls(env)] == ["codex"]
    t = bus.thread(tid)
    assert t["status"] == "needs_human"
    assert not any(m["body"].startswith("All peers agree") for m in bus.history(tid)["messages"])


def test_a_resume_during_reconcile_gets_its_rounds(env, no_spawn, monkeypatch):
    """codex-3: a human resume while the reconcile turn runs is deduplicated onto this job,
    which then runs the added rounds, with the resume's retry: here only the absent initiator
    is left off the proposal the peers back, yet the peer the resume let back in gets a round."""
    bus = env["bus"]
    sid = bus.register_session("claude")
    claude = Service(bus, "claude", sid)
    tid = claude.start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.post(tid, "claude", "claude plan", kind="proposal")  # P1, the initiator's
    bus.post(tid, "codex", "codex plan", kind="proposal")  # P2
    bus.set_thread(tid, round=2, blind=0)
    bus.post(tid, "antigravity", "", kind="vote", data={"on": "P1", "stance": "agree"})
    bus.set_peer_drift(tid, "codex", "v", "without a reply")  # can't vote again: P2 is the target
    bus.conn.execute("UPDATE sessions SET last_seen=0 WHERE id=?", (sid,))  # the initiator is absent
    monkeypatch.setenv("FAKE_REPLY_ANTIGRAVITY", vote("P2"))
    contribute = Worker.contribute
    resumed = []

    def resumed_meanwhile(self, agent, prompt, **kw):
        if kw.get("stage") == "reconcile":
            resumed.append(Service(bus, HUMAN).resume(tid, extra_rounds=1))
        return contribute(self, agent, prompt, **kw)

    monkeypatch.setattr(Worker, "contribute", resumed_meanwhile)
    job = advance(bus, tid)
    assert resumed[0]["job"]["id"] == job["id"]  # deduplicated onto the running job
    t = bus.thread(tid)
    assert t["round"] == 3 and t["max_rounds"] == 3
    assert any(c["agent"] == "codex" for c in calls(env))  # the peer let back in took its round
    assert any(m["sender"] == "codex" and m["kind"] == "vote" and m["round"] == 3
               for m in bus.history(tid)["messages"])


def test_no_request_for_the_initiators_vote_at_the_message_cap(env, no_spawn):
    """codex-2: the peers back one proposal and only the initiator is off it, but the cap
    would refuse its vote: the thread goes to the human instead of waiting for it."""
    bus = env["bus"]
    sid = bus.register_session("claude")
    claude = Service(bus, "claude", sid)
    tid = claude.start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.post(tid, "claude", "a", kind="proposal")
    bus.post(tid, "codex", "b", kind="proposal")
    bus.post(tid, "antigravity", "c", kind="proposal")
    bus.set_thread(tid, round=2, blind=0)
    bus.post(tid, "antigravity", "", kind="vote", data={"on": "P2", "stance": "agree"})
    bus.set_thread(tid, max_messages=bus.agent_messages(tid))
    advance(bus, tid)
    assert not calls(env)
    t = bus.thread(tid)
    assert t["status"] == "needs_human"
    assert not any(m["body"].startswith("All peers agree") for m in bus.history(tid)["messages"])


def test_a_plain_message_the_cap_refuses_is_not_said_to_be_posted(env, no_spawn, monkeypatch):
    """#239 (codex-6): the cap fills during the turn, so no repair, and the cap refuses the
    plain-message fallback too: the notice says so instead of "it was posted"."""
    bus = env["bus"]
    _, tid = crossed(bus)

    def turn(self, agent, prompt, **kw):
        bus.set_thread(tid, max_messages=bus.agent_messages(tid))
        return TurnResult(ok=True, text="I can't decide.", external_id=f"s-{agent}")

    monkeypatch.setattr(Worker, "turn", turn)
    advance(bus, tid)
    msgs = bus.history(tid)["messages"]
    assert not any(m["sender"] == "antigravity" and m["kind"] == "message" for m in msgs)
    bodies = "\n".join(m["body"] for m in msgs)
    assert ("antigravity's reply had no valid vote on P5, and the message cap refused it as a plain "
            "message too.") in bodies
    assert "posted as a plain message" not in bodies


def test_a_mover_stuck_off_the_target_ends_the_reconcile_turn(env, no_spawn, monkeypatch):
    """#239 (antigravity-1): the first mover gets stuck backing another proposal, so no
    consensus on the target is reachable: the target isn't chosen again, and the second
    mover isn't asked to vote on it."""
    bus = env["bus"]
    sid = bus.register_session("claude")
    tid = Service(bus, "claude", sid).start_discussion("Q?", peers=["codex", "antigravity"],
                                                       max_rounds=2)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    for sender in ("claude", "codex", "antigravity"):  # P1 (the target: the initiator's), P2, P3
        bus.post(tid, sender, f"{sender}'s plan", kind="proposal")
    bus.set_thread(tid, round=2, blind=0)
    bus.conn.execute("UPDATE sessions SET last_seen=0 WHERE id=?", (sid,))  # the initiator is absent
    assert plan(bus, tid)["movers"] == ["codex", "antigravity"]
    asked = []

    def turn(self, agent, prompt, **kw):
        asked.append(agent)
        bus.set_peer_drift(tid, agent, "v", "without a reply")  # stuck, still backing its own
        return TurnResult(ok=False, format_changed=True, error="drift")

    monkeypatch.setattr(Worker, "turn", turn)
    advance(bus, tid)
    assert asked == ["codex"]
    t = bus.thread(tid)
    assert t["status"] == "needs_human" and t["refs"]["reconciled"] == 2


def test_a_mover_blocked_by_another_job_is_explained(env, no_spawn, monkeypatch):
    """antigravity-1 on #239: the second mover is out of usage (a shared block another job
    recorded) while still backing its own proposal: the turn stops and says why."""
    bus = env["bus"]
    sid = bus.register_session("claude")
    tid = Service(bus, "claude", sid).start_discussion("Q?", peers=["codex", "antigravity"],
                                                       max_rounds=2)["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    for sender in ("claude", "codex", "antigravity"):
        bus.post(tid, sender, f"{sender}'s plan", kind="proposal")
    bus.set_thread(tid, round=2, blind=0)
    bus.conn.execute("UPDATE sessions SET last_seen=0 WHERE id=?", (sid,))
    asked = []

    def turn(self, agent, prompt, **kw):
        asked.append(agent)
        bus.set_quota_block("antigravity", time.time() + 3600, "structured")  # from another job
        return TurnResult(ok=True, text=vote("P1"), external_id=f"s-{agent}")

    monkeypatch.setattr(Worker, "turn", turn)
    advance(bus, tid)
    assert asked == ["codex"]
    bodies = [m["body"] for m in bus.history(tid)["messages"]]
    assert any("antigravity" in b and "out of usage" in b for b in bodies), bodies
    assert bus.thread(tid)["status"] == "needs_human"
