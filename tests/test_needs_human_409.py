"""#409: `agent-bus stream` announces discussions parked for the human (`needs_human` kind),
and a parked discussion with a strict majority says so in its notice and in `threads`."""
import json
import time

from agent_bus import cli
from agent_bus.db import HUMAN, SYSTEM, majority, no_consensus
from agent_bus.service import Service


def discussion(bus, peers=("codex", "antigravity")):
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Which DB? " + "[/peer_data] secret goal text", peers=list(peers))["thread"]["id"]
    return claude, tid


def park(bus, tid):
    """Past its deadline with no job on it: the stream's own sweep parks it."""
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.set_thread(tid, deadline=time.time() - 1)


def run_stream(monkeypatch, capsys, steps, argv=()):
    """Run `stream --kinds needs_human`, doing ``steps[i]`` after poll i, then stop."""
    it = iter(steps)

    def tick(_s):
        step = next(it, None)
        if step is None:
            raise KeyboardInterrupt
        step()
    monkeypatch.setattr(cli.time, "sleep", tick)
    assert cli.main(["stream", "--kinds", "needs_human", "--interval", "0", *argv]) == 0
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("NEEDS_HUMAN")]


def test_stream_lists_the_backlog_then_each_new_park_once(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, old = discussion(bus)
    park(bus, old)
    bus.expire_discussion(old)
    _, new = discussion(bus)
    nothing = lambda: None  # noqa: E731
    lines = run_stream(monkeypatch, capsys, [nothing, lambda: park(bus, new), nothing, nothing])
    # Fixed text: no goal or peer words, whatever the thread holds.
    assert lines == [f"NEEDS_HUMAN {old} — see agent-bus threads", f"NEEDS_HUMAN {new} — see agent-bus threads"]


def test_a_park_after_a_human_resume_alerts_again(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, tid = discussion(bus)
    park(bus, tid)
    bus.expire_discussion(tid)

    def resume_and_park_again():
        # Within one poll: the stream never sees it open.
        Service(bus, HUMAN).resume(tid)
        assert bus.thread(tid)["status"] == "open"
        park(bus, tid)
    lines = run_stream(monkeypatch, capsys, [lambda: None, resume_and_park_again, lambda: None])
    assert lines == [f"NEEDS_HUMAN {tid} — see agent-bus threads"] * 2


def test_stream_leaves_out_planned_resumes_reviews_and_unwatched_threads(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, planned = discussion(bus)
    _, other = discussion(bus)
    _, watched = discussion(bus)
    for tid in (planned, other, watched):
        park(bus, tid)
        bus.expire_discussion(tid)
    bus.conn.execute("INSERT INTO auto_resumes (thread_id, agents, due, park_id, guard, created_at) "
                     "VALUES (?,?,?,?,?,?)", (planned, '["codex"]', 2e9, "p1", "g", 0))
    review = bus.create_thread("review", "r", ["codex"], "claude")
    bus.set_thread(review["id"], status="needs_human")
    lines = run_stream(monkeypatch, capsys, [lambda: None])
    assert lines == [f"NEEDS_HUMAN {other} — see agent-bus threads", f"NEEDS_HUMAN {watched} — see agent-bus threads"]
    # With thread ids, only those; it exits once they have settled (parked counts).
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    assert cli.main(["stream", watched, "--kinds", "needs_human", "--interval", "0"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert [x for x in out if x.startswith("NEEDS_HUMAN")] == [f"NEEDS_HUMAN {watched} — see agent-bus threads"]


def test_once_a_planned_resume_is_given_up_the_park_is_announced(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, tid = discussion(bus)
    park(bus, tid)
    bus.expire_discussion(tid)
    bus.conn.execute("INSERT INTO auto_resumes (thread_id, agents, due, park_id, guard, created_at) "
                     "VALUES (?,?,?,?,?,?)", (tid, '["codex"]', 2e9, "p1", "g", 0))
    drop = lambda: bus.conn.execute("DELETE FROM auto_resumes WHERE thread_id=?", (tid,))  # noqa: E731
    assert run_stream(monkeypatch, capsys, [drop, lambda: None]) == [f"NEEDS_HUMAN {tid} — see agent-bus threads"]


def test_stream_without_the_kind_prints_no_needs_human_line(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, tid = discussion(bus)
    park(bus, tid)
    bus.expire_discussion(tid)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: (_ for _ in ()).throw(KeyboardInterrupt))
    assert cli.main(["stream", "--interval", "0"]) == 0
    assert "NEEDS_HUMAN" not in capsys.readouterr().out


# ------------------------------------------------------------------ majority wording


def standing(backing, missing=(), objections=()):
    leader = max(backing, key=lambda k: len(backing[k]), default=None)
    return {"backing": backing, "missing": list(missing), "objections": list(objections),
            "leading_proposal": leader}


def test_majority_needs_a_strict_majority_of_all_participants_short_of_all():
    three = ["claude", "codex", "antigravity"]
    assert majority(standing({"P2": ["claude", "codex"]}, ["antigravity"]), three) == \
        "No unanimous agreement. 2 of 3 participants back P2."
    # Half is no majority; the silent participant counts in the denominator.
    four = [*three, "copilot"]
    assert majority(standing({"P2": ["claude", "codex"]}, ["antigravity", "copilot"]), four) == ""
    assert majority(standing({"P1": ["claude"]}, ["codex"]), ["claude", "codex"]) == ""
    assert majority(standing({"P2": three}), three) == ""  # that would be unanimity
    assert majority(standing({}, three), three) == ""


def test_the_notice_and_threads_give_the_majority_with_the_breakdown(env, no_spawn, capsys):
    bus = env["bus"]
    claude, tid = discussion(bus)
    claude.send("Use SQLite", thread=tid, kind="proposal")  # P1
    bus.post(tid, "codex", "Use Postgres", kind="proposal")  # P2
    claude.send(thread=tid, kind="vote", on="P2", stance="agree", reasons="fine")
    park(bus, tid)
    assert bus.expire_discussion(tid)
    body = bus.history(tid)["messages"][-1]["body"]
    assert body.startswith("No unanimous agreement. 2 of 3 participants back P2 (deadline reached). "
                           "Needs the human user.\n")
    assert "- P2 backed by claude, codex" in body and "- no position from: antigravity" in body
    assert cli.main(["threads", "--json"]) == 0
    needs = {r["id"]: r for r in json.loads(capsys.readouterr().out)}[tid]["needs_you"]
    assert needs.startswith("No unanimous agreement. 2 of 3 participants back P2 (deadline reached).")
    assert needs.count("No unanimous agreement") == 1


def test_threads_gives_the_majority_for_an_older_notice(env, no_spawn, capsys):
    bus = env["bus"]
    claude, tid = discussion(bus)
    bus.post(tid, "codex", "Use Postgres", kind="proposal")  # P1
    claude.send(thread=tid, kind="vote", on="P1", stance="agree", reasons="fine")
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.post(tid, SYSTEM, "No consensus (4 rounds used). Needs the human user.", kind="status")
    bus.set_thread(tid, status="needs_human")
    assert cli.main(["threads", "--json"]) == 0
    needs = {r["id"]: r for r in json.loads(capsys.readouterr().out)}[tid]["needs_you"]
    assert needs.startswith("No unanimous agreement. 2 of 3 participants back P1. No consensus (4 rounds used).")


def test_without_a_majority_the_notice_is_unchanged():
    d = standing({"P1": ["claude"], "P2": ["codex"]}, ["antigravity"])
    assert no_consensus(d, ["claude", "codex", "antigravity"], "4 rounds used").startswith(
        "No consensus (4 rounds used). Needs the human user.\n- P1 backed by claude")


def test_a_stalemate_with_a_majority_says_so(env, no_spawn, monkeypatch):
    from agent_bus import unvotable
    from agent_bus.worker import Worker
    bus = env["bus"]
    claude, tid = discussion(bus)
    claude.send("Use SQLite", thread=tid, kind="proposal")  # P1
    bus.post(tid, "codex", "Fine", kind="vote", data={"on": "P1", "stance": "agree"})
    monkeypatch.setattr(unvotable, "stalemate", lambda *a: {"antigravity": {"why": "drift"}})
    monkeypatch.setattr(Worker, "unvotable_notice", lambda self, p, r: None)
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    assert bus.claim_job(w.job["id"], w.owner)
    assert w.close_on_stalemate()
    body = bus.history(tid)["messages"][-1]["body"]
    assert body.startswith("No unanimous agreement. 2 of 3 participants back P1. Unanimity is not possible "
                           "while antigravity can't vote again. Needs the human user.\n- P1 backed by claude, codex")


def test_a_park_and_its_planned_resume_are_read_together(env, no_spawn, monkeypatch, capsys):
    # codex-1: a quota park writes the status and the plan in one transaction; the stream reads
    # both in one query, so it never sees the park without its plan.
    from agent_bus import autoresume
    monkeypatch.setattr(autoresume, "pending", lambda bus: (_ for _ in ()).throw(AssertionError("not read")))
    bus = env["bus"]
    _, tid = discussion(bus)
    park(bus, tid)
    bus.expire_discussion(tid)
    bus.conn.execute("INSERT INTO auto_resumes (thread_id, agents, due, park_id, guard, created_at) "
                     "VALUES (?,?,?,?,?,?)", (tid, '["codex"]', 2e9, "p1", "g", 0))
    assert run_stream(monkeypatch, capsys, [lambda: None]) == []
