"""An agent resumes a stuck thread it started, by the `resume` tool or (as pr:agent) from its shell;
one the human user cancelled stays theirs to reopen."""
import asyncio
import json
import time

import pytest

from agent_bus import autoresume, cli, mcp_server
from agent_bus.db import HUMAN, PR_AGENT, BusError
from agent_bus.service import Service
from test_debrief import run_job
from test_finish_discussion_409 import parked


def test_the_initiator_resumes_its_parked_discussion(env, no_spawn, monkeypatch):
    bus = env["bus"]
    svc, tid = parked(env, monkeypatch)
    res = svc.resume(tid, extra_rounds=1)
    t = bus.thread(tid)
    assert t["status"] == "open" and t["max_rounds"] == t["round"] + 1
    assert res["job"]["id"] and "wait(" in res["next"]
    assert bus.history(tid)["messages"][-1]["body"].startswith("Resumed by claude with 1 more round(s).")
    assert bus.human_actions(tid) == []  # an agent's resume is never recorded as the human's
    run_job(bus, tid)
    assert bus.thread(tid)["round"] == 2


def test_who_and_what_is_refused(env, no_spawn, monkeypatch):
    bus = env["bus"]
    svc, tid = parked(env, monkeypatch)
    for who in ("codex", PR_AGENT):
        with pytest.raises(BusError) as e:
            Service(bus, who).resume(tid)
        assert e.value.code == "NOT_INITIATOR"
    for rounds in (0, 11):
        with pytest.raises(ValueError):
            svc.resume(tid, extra_rounds=rounds)
    assert bus.thread(tid)["status"] == "needs_human"
    Service(bus, HUMAN).cancel(tid)
    with pytest.raises(BusError) as e:
        svc.resume(tid)
    assert e.value.code == "THREAD_CANCELLED" and bus.thread(tid)["status"] == "cancelled"
    assert Service(bus, HUMAN).resume(tid)["thread"]["status"] == "open"


def test_the_mcp_tool(env, no_spawn, monkeypatch):
    bus = env["bus"]
    _, tid = parked(env, monkeypatch)
    server = mcp_server.build("claude", bus=bus)
    res = asyncio.run(server.call_tool("resume", {"thread": tid, "rounds": 3}))
    assert json.loads(res.content[0].text)["thread"]["status"] == "open"
    assert bus.thread(tid)["max_rounds"] == 4 and "resume" in mcp_server.ACTING_TOOLS


def test_the_cli_from_an_agents_shell_never_acts_as_another_agent(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, theirs = parked(env, monkeypatch)
    monkeypatch.setenv(cli.HARNESS_ENV[0], "1")
    assert cli.main(["resume", theirs]) == 2
    assert "NOT_INITIATOR" in capsys.readouterr().err and bus.thread(theirs)["status"] == "needs_human"
    # The human typing in an agent's shell, past the guard, still acts as the human.
    monkeypatch.setenv("AGENT_BUS_ALLOW_HUMAN", "1")
    assert cli.main(["resume", theirs]) == 0
    assert "Resumed by the human user" in bus.history(theirs)["messages"][-1]["body"]


def test_hints_name_the_call_their_reader_can_make(env):
    from agent_bus import unvotable
    from agent_bus.db import resume_call
    assert resume_call("t-1", "claude") == 'call resume("t-1") (the human user: `agent-bus resume t-1`)'
    for who in (HUMAN, PR_AGENT):  # neither has the tool
        assert resume_call("t-1", who) == "run `agent-bus resume t-1`"
    why = {"why": "remote"}
    assert 'call resume("t-1")' in unvotable.describe("codex@nuc", why, "t-1", who="claude")
    assert "call resume" not in unvotable.describe("codex@nuc", why, "t-1", who=PR_AGENT)


def test_errors_give_pr_agent_the_command_and_an_agent_the_tool(env, no_spawn):
    from test_review_rounds import git_repo
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    for who, says in (("claude", "call resume("), (PR_AGENT, "run `agent-bus resume")):
        svc = Service(bus, who, bus.register_session(who) if who == "claude" else None)
        tid = svc.request_review("codex", str(repo), base, head, change_id=who.replace(":", "-"),
                                 review_only=True)["thread"]["id"]
        bus.conn.execute("UPDATE jobs SET status='failed' WHERE thread_id=?", (tid,))
        bus.set_thread(tid, status="needs_human")
        with pytest.raises(BusError) as e:
            svc._no_same_head_rerun(bus.thread(tid), base, head)
        assert e.value.code == "REVIEW_FAILED" and says in e.value.message


def test_resuming_a_review_whose_pass_is_running_says_wait(env, no_spawn):
    from test_review_rounds import git_repo
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    svc = Service(bus, "claude", bus.register_session("claude"))
    tid = svc.request_review("codex", str(repo), base, commit("one\n"))["thread"]["id"]
    res = svc.resume(tid)
    assert not res.get("job") and "wait(" in res["next"] and "request_review" not in res["next"]


def test_an_agents_resume_leaves_shared_usage_blocks_and_other_threads_alone(env, no_spawn, monkeypatch):
    """codex-2: only the human's resume lifts a block, which other threads wait on too."""
    from test_quota import BASE, HEAD
    bus = env["bus"]
    monkeypatch.setenv("FAKE_EXHAUSTED", "codex")
    monkeypatch.setattr("agent_bus.worker.Worker.review_diff", lambda self, refs, interdiff: ("diff", "Diff"))
    mine = Service(bus, "claude", bus.register_session("claude"))
    tids = []
    for svc in (Service(bus, HUMAN), mine):
        tids.append(svc.request_review("codex", str(env["repo"]), BASE, HEAD, change_id=svc.agent)["thread"]["id"])
    for tid in tids:
        run_job(bus, tid)
        assert bus.thread(tid)["status"] == "needs_human"
    block, plans = bus.quota_block("codex"), autoresume.pending(bus)
    assert block and {p["thread_id"] for p in plans} == set(tids)
    jobs = len(no_spawn)
    with pytest.raises(BusError) as e:
        mine.resume(tids[1])
    assert e.value.code == "USAGE_EXHAUSTED" and f"agent-bus resume {tids[1]}" in e.value.message
    assert bus.quota_block("codex") == block and autoresume.pending(bus) == plans and len(no_spawn) == jobs
    assert bus.thread(tids[1])["status"] == "needs_human"
    bus.clear_quota("codex", waiting=[])  # the limit is over
    assert mine.resume(tids[1])["job"]
    assert [p["thread_id"] for p in autoresume.pending(bus)] == [tids[0]]


def test_an_agents_resume_of_a_discussion_a_block_would_park_again_is_refused(env, no_spawn, monkeypatch):
    bus = env["bus"]
    svc, tid = parked(env, monkeypatch)
    other = bus.standings(tid)
    bus.set_quota_block("codex", time.time() + 600, "structured", "limit")
    monkeypatch.setattr(bus, "standings", lambda t: {p: {**s, "stance": None, "proposal_id": None}
                                                     for p, s in other.items()})
    with pytest.raises(BusError) as e:
        svc.resume(tid)
    assert e.value.code == "USAGE_EXHAUSTED" and bus.quota_block("codex")
    # While it backs a proposal the others can still agree on, the discussion can go on.
    monkeypatch.setattr(bus, "standings", lambda t: {p: {**s, "stance": "agree", "proposal_id": "P1"}
                                                     for p, s in other.items()})
    assert svc.resume(tid)["thread"]["status"] == "open" and bus.quota_block("codex")


def test_expired_credentials_point_an_agent_to_the_humans_resume(env, no_spawn, monkeypatch):
    import threading
    from types import SimpleNamespace

    from agent_bus.worker import Worker
    said = []
    w = SimpleNamespace(_quota_lock=threading.Lock(), quota_noticed=set(), debriefing=False, thread_id="t-1",
                        config=Service(env["bus"], "claude").config, system=said.append,
                        retry_hint=lambda: "RETRY", thread=lambda: {"initiator": "claude"})
    block = {"source": "auth", "until": time.time() + 600, "scope": "", "estimated": 1}
    Worker.quota_notice(w, "codex", block)
    w.quota_noticed, w.thread = set(), lambda: {"initiator": HUMAN}
    Worker.quota_notice(w, "codex", block)
    assert "the human user can run `agent-bus resume t-1`" in said[0] and "RETRY" not in said[0]
    assert "RETRY" in said[1]


def test_reviewers_are_told_which_agent_resumed_a_pass_the_human_asked_for(env, no_spawn, monkeypatch):
    """codex-1: the retry isn't presented as the human's own."""
    from agent_bus.worker import requested_note
    from test_review_rounds import git_repo
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setattr(Service, "_mapped_pr", lambda self, t: self.agent in (HUMAN, PR_AGENT))
    for starter, asker in ((PR_AGENT, HUMAN), (HUMAN, None)):
        tid = Service(bus, starter).request_review("codex", str(repo), base, head, review_only=True,
                                                   change_id=starter.replace(":", "-"))["thread"]["id"]
        if asker:
            bus.set_thread(tid, refs=json.dumps({**bus.thread(tid)["refs"], "requested_by": asker}))
        bus.conn.execute("UPDATE jobs SET status='failed' WHERE thread_id=?", (tid,))
        bus.set_thread(tid, status="needs_human")
        Service(bus, PR_AGENT).resume(tid)
        t = bus.thread(tid)
        note = requested_note(t, t["refs"])
        assert "resumed by pr:agent" in note and "not by the human user" in note
        # What the reviewer is actually sent says so.
        run_job(bus, tid)
        assert "resumed by pr:agent" in env["log"].read_text().splitlines()[-1]
        # The human's own resume says nothing of an agent.
        bus.set_thread(tid, status="needs_human")
        Service(bus, HUMAN).resume(tid)
        t = bus.thread(tid)
        assert "resumed_by" not in t["refs"] and "resumed by" not in requested_note(t, t["refs"])


@pytest.mark.parametrize("pushback", [False, True])
def test_a_block_on_a_reviewer_that_would_not_run_does_not_refuse_the_resume(env, no_spawn, pushback):
    """codex-4: a several-reviewer review awaiting its next head runs nobody on a resume; a
    pushback still due its verdict reruns the reviewer that asked for changes."""
    from test_review_rounds import git_repo
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    svc = Service(bus, "claude", bus.register_session("claude"))
    tid = svc.request_review(None, str(repo), base, head, reviewers=["codex", "antigravity"])["thread"]["id"]
    run_job(bus, tid)
    assert bus.review_standings(tid)["changes_requested"] == ["codex"]
    if pushback:
        svc.send("evidence", thread=tid)
        svc.request_review(None, str(repo), base, head, prev_head_commit_id=head, reviewers=["codex", "antigravity"])
        bus.conn.execute("UPDATE jobs SET status='failed' WHERE thread_id=?", (tid,))
        bus.set_thread(tid, status="needs_human")
    block = bus.set_quota_block("codex", time.time() + 600, "structured", "limit")
    if pushback:
        with pytest.raises(BusError) as e:
            svc.resume(tid)
        assert e.value.code == "USAGE_EXHAUSTED"
        return
    before = len(env["log"].read_text().splitlines())
    assert svc.resume(tid)["thread"]["status"] == "open"
    run_job(bus, tid)
    assert len(env["log"].read_text().splitlines()) == before  # no peer ran
    assert bus.quota_block("codex")["until"] == block["until"]
