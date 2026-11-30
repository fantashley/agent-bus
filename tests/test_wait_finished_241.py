"""#241: `wait` on a finished review (every required reviewer approved, or finish_review) returns
at once, unless a debrief job is queued or running.  #208/#209 already made it so; this pins it
for a several-reviewer review and a finished one."""
import pytest

from agent_bus import mcp_server
from agent_bus.service import Service

from test_git import git_repo
from test_review_rounds import run_job
from test_wait import call
from test_wait_settled_206 import timed_wait

BOTH = ["codex", "antigravity"]


def review(env, monkeypatch, approve):
    bus, repo = env["bus"], env["repo"]
    sh = git_repo(repo)
    base = sh("git", "rev-parse", "HEAD")
    (repo / "a.txt").write_text("one\n")
    sh("git", "commit", "-qam", "one")
    head = sh("git", "rev-parse", "HEAD")
    server = mcp_server.build("claude", bus=bus)
    tid = call(server, "request_review", {"reviewers": BOTH, "repo": str(repo), "base_commit_id": base,
                                          "head_commit_id": head, "review_only": not approve})["thread"]["id"]
    monkeypatch.setenv("FAKE_APPROVE", "codex,antigravity" if approve else "")
    run_job(bus, tid)
    return server, tid


@pytest.mark.parametrize("how", ["approved", "finished"])
def test_wait_on_a_finished_review_returns_at_once(env, no_spawn, monkeypatch, how):
    server, tid = review(env, monkeypatch, how == "approved")
    if how == "finished":
        call(server, "finish_review", {"thread": tid, "reason": "enough"})
    assert env["bus"].thread(tid)["status"] == "resolved"
    res, took = timed_wait(server, tid)
    if "messages" in res:  # the outcome itself, first
        res, took = timed_wait(server, tid)
    assert took < 1 and res["status"] == "timeout" and res["next_action"].startswith("done:"), res
    call(server, "debrief", {"thread": tid})  # queued (never spawned here): its replies come here
    res, took = timed_wait(server, tid, 2)
    assert took >= 1.5 and res["next_action"].startswith("wait:")
