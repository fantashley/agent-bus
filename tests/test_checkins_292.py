"""#292: check-ins partway through a review pass.  Claude Code takes the check-in on its
stream-json stdin while the turn runs ("steer"); Codex and Antigravity are stopped after a tool
call and their session resumed with it ("resume"); Copilot gets none.  The fake CLIs stand in for
the live behaviour recorded in docs/mid-turn-check-ins.md."""
import json
import time

import pytest

from agent_bus import config as cfg
from agent_bus import peers, prompts, worker
from agent_bus.db import HUMAN
from agent_bus.peers import CheckIns, CopilotAdapter, TurnResult, _CheckInPlan, adapter
from agent_bus.service import Service
from agent_bus.worker import Worker, checkin_message

from test_review_rounds import calls, git_repo, run_job

VERDICT = json.dumps({"verdict": "approve", "summary": "fine from what I had", "findings": []})


@pytest.fixture
def quick(monkeypatch):
    """Check-ins however little time is left, and a short grace after claude's result."""
    monkeypatch.setattr(peers, "CHECKIN_MIN_LEFT_S", 0.0)
    monkeypatch.setattr(peers, "STDIN_GRACE_S", 1.0)


def message(share, left, paused):
    return f"agent-bus check-in at {share}" + (" (paused)" if paused else "")


def run(agent, env, timeout=8.0, shares=(0.2,)):
    events = []
    ad = adapter(agent, cfg.Config.load())
    res = ad.run("Review this.", str(env["repo"]), timeout, lambda k, t: events.append((k, t)),
                 checkins=CheckIns(shares, message))
    return res, events


def kinds(events, kind):
    return [t for k, t in events if k == kind]


def test_claude_takes_the_check_in_mid_turn_on_its_stdin(env, quick, monkeypatch):
    monkeypatch.setenv("FAKE_TOOL_STEPS", "8")
    monkeypatch.setenv("FAKE_STEP_S", "0.4")
    monkeypatch.setenv("FAKE_REPLY_CLAUDE", VERDICT)
    res, events = run("claude", env)
    assert res.ok and res.text == VERDICT
    # One CLI run, its prompt on a stream-json stdin.
    [call] = calls(env)
    assert call["argv"][call["argv"].index("--input-format") + 1] == "stream-json"
    assert call["prompt"].endswith("Review this.")
    assert kinds(events, "checkin") == ["sent a check-in into the running turn at 20% of its time limit, about "
                                        "1 minute left"]
    # The model saw it before the turn ended, and answered with a progress line.
    assert any("steered by the check-in" in n for n in kinds(events, "progress_note"))


def test_claude_without_check_ins_reads_its_prompt_to_eof(env, monkeypatch):
    ad = adapter("claude", cfg.Config.load())
    res = ad.run("Hello.", str(env["repo"]), 30.0, lambda *a: None)
    assert res.ok
    [call] = calls(env)
    assert "--input-format" not in call["argv"]


def test_a_check_in_too_late_for_claudes_turn_doesnt_become_a_turn_of_its_own(env, quick, monkeypatch):
    # No tool call after the check-in: Claude Code would run it after the result, as another turn.
    monkeypatch.setenv("FAKE_REPLY_DELAY_S", "2.5")
    monkeypatch.setenv("FAKE_REPLY_CLAUDE", VERDICT)
    start = time.monotonic()
    res, events = run("claude", env)
    assert res.ok and res.text == VERDICT  # not "SECOND TURN"
    assert kinds(events, "checkin") and time.monotonic() - start < 8


def test_a_late_check_ins_failing_turn_doesnt_fail_claudes_result(env, quick, monkeypatch):
    monkeypatch.setenv("FAKE_REPLY_DELAY_S", "2.5")
    monkeypatch.setenv("FAKE_LATE_EXIT", "1")
    monkeypatch.setenv("FAKE_REPLY_CLAUDE", VERDICT)
    res, events = run("claude", env)
    assert kinds(events, "checkin") and res.ok and res.text == VERDICT


def test_an_armed_check_in_doesnt_stop_a_turn_with_too_little_time_left(env, monkeypatch):
    # Armed with 3.6 s of 4 left; its tool call ends with 1.5 s left, under the 2 s minimum.
    monkeypatch.setattr(peers, "CHECKIN_MIN_LEFT_S", 2.0)
    monkeypatch.setenv("FAKE_TOOL_STEPS", "1")
    monkeypatch.setenv("FAKE_STEP_S", "2.5")
    monkeypatch.setenv("FAKE_REPLY_CODEX", VERDICT)
    res, events = run("codex", env, timeout=4.0, shares=(0.1,))
    assert res.ok and res.text == VERDICT
    assert len(calls(env)) == 1 and not kinds(events, "checkin")


@pytest.mark.parametrize("agent", ["codex", "antigravity"])
def test_a_resume_check_in_stops_after_a_tool_call_and_resumes_the_session(env, quick, monkeypatch, agent):
    monkeypatch.setenv("FAKE_TOOL_STEPS", "12")
    monkeypatch.setenv("FAKE_STEP_S", "0.4")
    monkeypatch.setenv(f"FAKE_REPLY_{agent.upper()}", VERDICT)
    res, events = run(agent, env)
    assert res.ok and res.text == VERDICT
    first, resumed = [c for c in calls(env) if c["agent"] == agent]
    assert "agent-bus check-in" not in first["prompt"]
    assert resumed["prompt"].endswith("agent-bus check-in at 0.2 (paused)")
    sid = res.external_id
    if agent == "codex":
        assert "resume" in resumed["argv"] and resumed["argv"][-2] == sid
    else:
        assert resumed["argv"][resumed["argv"].index("--conversation") + 1] == sid
    [note] = kinds(events, "checkin")
    assert note.startswith("stopped the turn after a tool call at 20% of its time limit; resuming its session "
                           "with a check-in, about ")
    # It stopped between tool calls: the first run's tool calls all ended.
    assert len(kinds(events, "tool")) < 12
    assert kinds(events, "progress_note") == ["resumed after the check-in; writing the verdict; about 1 minute left"]
    if agent == "codex":
        assert res.usage["output"] == 12  # the session's running total, two turns of it (6 each)


def test_the_time_limit_covers_the_resumed_run_too(env, quick, monkeypatch):
    monkeypatch.setenv("FAKE_TOOL_STEPS", "40")
    monkeypatch.setenv("FAKE_STEP_S", "0.3")
    monkeypatch.setenv("FAKE_REPLY_DELAY_S", "20")  # the resumed run hangs before its reply
    start = time.monotonic()
    res, events = run("codex", env, timeout=3.0, shares=(0.3,))
    assert kinds(events, "checkin") and len(calls(env)) == 2
    assert not res.ok and res.timed_out and time.monotonic() - start < 6


def test_copilot_gets_no_check_ins():
    assert CopilotAdapter.checkin_mode is None


def test_no_check_in_with_too_little_time_left():
    sent = []
    send = lambda line, done: sent.append(line) or done(True)  # noqa: E731
    plan = _CheckInPlan("steer", CheckIns((0.5, 0.8), message), 0.0, 1000.0, lambda t: t)
    plan.tick(100.0, send)
    assert sent == []
    plan.tick(500.0, send)
    assert sent == ["agent-bus check-in at 0.5"] and plan.drain() == [
        "sent a check-in into the running turn at 50% of its time limit, about 8 minutes left"]
    # The 80% check-in falls due with less than CHECKIN_MIN_LEFT_S left: the wrap-up covers that.
    plan.tick(960.0, send)
    assert len(sent) == 1 and plan.due == [] and plan.drain() == []


def test_a_later_share_replaces_a_resume_check_in_still_waiting(monkeypatch):
    monkeypatch.setattr(peers, "CHECKIN_MIN_LEFT_S", 0.0)
    plan = _CheckInPlan("resume", CheckIns((0.5, 0.8), message), 0.0, 100.0, lambda t: t)
    plan.tick(55.0, None)
    assert plan.armed == 0.5
    plan.tick(85.0, None)
    assert plan.armed == 0.8 and plan.due == []


def test_the_check_in_text():
    early = checkin_message(0.5, 600, False)
    assert early.startswith("agent-bus check-in: 50% of this pass's time limit has passed; about 10 minutes left "
                            "(until about ")
    # No estimate of the time left (#298): the check-in itself says it.
    assert '"Progress: <what is done>; <what is left>", then' in early and "about N minutes" not in early
    assert "stop searching" in early and "paused" not in early and "wrapping up" not in early
    late = checkin_message(0.8, 240, True)
    assert "about 4 minutes left" in late and prompts.CHECKIN_PAUSED.strip() in late
    assert "start wrapping up now" in late and late.endswith("in the format this pass's prompt gave.")


def review(env, reviewer="codex"):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("rotated\n")
    tid = Service(bus, HUMAN).request_review(reviewer, str(repo), base, head)["thread"]["id"]
    return bus, tid


def record_checkins(monkeypatch, *results):
    seen, it = [], iter(results)

    def run_cli(self, ad, commands, snap, prompt, cwd, timeout, emit, **kw):
        seen.append(kw.get("checkins"))
        return next(it)
    monkeypatch.setattr(Worker, "run_cli", run_cli)
    return seen


def test_a_review_pass_gets_check_ins_and_its_wrap_up_none(env, no_spawn, monkeypatch):
    bus, tid = review(env)
    timed_out = TurnResult(ok=False, text="Progress: still searching", external_id="s1", error="turn timed out",
                           timed_out=True)
    seen = record_checkins(monkeypatch, timed_out, TurnResult(ok=True, text=VERDICT, external_id="s1"))
    run_job(bus, tid)
    pass_, wrap = seen
    assert pass_.shares == worker.CHECKIN_SHARES == (0.5, 0.8) and pass_.message is checkin_message
    assert wrap is None
    assert bus.last_verdict(tid, "codex")["data"]["verdict"] == "approve"


def test_a_repair_turn_and_a_debrief_get_no_check_ins(env, no_spawn, monkeypatch):
    bus, tid = review(env)
    seen = record_checkins(monkeypatch, TurnResult(ok=True, text="no verdict here", external_id="s1"),
                           TurnResult(ok=True, text=VERDICT, external_id="s1"),
                           TurnResult(ok=True, text="it went fine", external_id="s1"))
    run_job(bus, tid)
    assert seen[0] is not None and seen[1] is None  # the pass, then its repair turn
    Service(bus, HUMAN).debrief(tid)
    run_job(bus, tid)
    assert len(seen) == 3 and seen[2] is None


def test_discussion_turns_get_no_check_ins(env, no_spawn, monkeypatch):
    bus = env["bus"]
    seen = []
    real = Worker.run_cli

    def run_cli(self, ad, commands, snap, prompt, cwd, timeout, emit, **kw):
        seen.append(kw.get("checkins"))
        return real(self, ad, commands, snap, prompt, cwd, timeout, emit, **kw)
    monkeypatch.setattr(Worker, "run_cli", run_cli)
    tid = Service(bus, HUMAN).start_discussion("Pick a store", ["codex", "claude"])["thread"]["id"]
    run_job(bus, tid)
    assert seen and all(c is None for c in seen)


def test_a_looping_reviewer_gets_a_check_in_and_still_gives_its_verdict(env, no_spawn, quick, monkeypatch):
    # End to end: the fake codex keeps calling tools; at the check-in it is stopped after one,
    # resumed with the check-in, writes its progress note and gives the verdict.
    monkeypatch.setattr(worker, "CHECKIN_SHARES", (0.04,))  # about 2.4 s into the 60 s test limit
    monkeypatch.setenv("FAKE_TOOL_STEPS", "40")
    monkeypatch.setenv("FAKE_STEP_S", "0.3")
    monkeypatch.setenv("FAKE_REPLY_CODEX", VERDICT)
    bus, tid = review(env)
    run_job(bus, tid)
    assert bus.last_verdict(tid, "codex")["data"]["verdict"] == "approve"
    events = bus.events(tid, agent="codex")
    assert [e["text"][:40] for e in events if e["kind"] == "checkin"] == [
        "stopped the turn after a tool call at 4%"]
    [resumed] = [c for c in calls(env) if c["agent"] == "codex" and "agent-bus check-in" in c["prompt"]]
    assert "agent-bus paused your turn for this check-in" in resumed["prompt"]
    notes = [e["text"] for e in events if e["kind"] == "progress_note"]
    assert notes == ["resumed after the check-in; writing the verdict; about 1 minute left"]
    peer = Service(bus, HUMAN).progress(tid)["peers"]["codex"]
    assert "resumed after the check-in" in peer["note"]
    # One pass: no wrap-up, no repair.
    starts = [e["purpose"] for e in events if e["kind"] == "turn_start"]
    assert starts == ["pass"]


def test_a_tool_batch_is_one_boundary_once_every_call_in_it_ended(env):
    from agent_bus.peers import StreamState
    noop = lambda *a: None  # noqa: E731
    agy, st = adapter("antigravity", cfg.Config.load()), StreamState()
    for idx in (1, 2):
        agy.parse_line({"event": "step_update", "step_update": {"step_type": "tool", "step_index": idx,
                                                                "state": "ACTIVE", "tool_name": "read_file"}}, st, noop)
    agy.parse_line({"event": "step_update", "step_update": {"step_type": "tool", "step_index": 1, "state": "DONE"}},
                   st, noop)
    assert not st.boundary
    agy.parse_line({"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "state": "DONE"}},
                   st, noop)
    assert st.boundary and not st.pending
    codex, st = adapter("codex", cfg.Config.load()), StreamState()
    for iid in ("a", "b"):
        codex.parse_line({"type": "item.started", "item": {"id": iid, "type": "command_execution"}}, st, noop)
    codex.parse_line({"type": "item.completed", "item": {"id": "a", "type": "command_execution"}}, st, noop)
    assert not st.boundary
    st.boundary = False
    codex.parse_line({"type": "item.completed", "item": {"id": "b", "type": "command_execution"}}, st, noop)
    assert st.boundary


def test_shares_due_while_a_turn_is_paused_are_covered_by_its_check_in(env, quick, monkeypatch):
    # Both shares fall due before the first tool call ends: one check-in, one resume.
    monkeypatch.setenv("FAKE_TOOL_STEPS", "3")
    monkeypatch.setenv("FAKE_STEP_S", "1.5")
    monkeypatch.setenv("FAKE_REPLY_CODEX", VERDICT)
    res, events = run("codex", env, timeout=8.0, shares=(0.05, 0.1))
    assert res.ok and len(kinds(events, "checkin")) == 1 and len(calls(env)) == 2
