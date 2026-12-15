"""#225: Copilot's environment summary doesn't list the review's copy of the head, which it gets
with --add-dir, so its review prompts say the copy is readable; other reviewers' don't change."""
import json

from agent_bus import prompts
from agent_bus.service import Service

from test_peer_commands import run_review
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

HIGH = json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]})
NOTE = "Your environment summary may not list this copy"


def flag_after(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]


def test_a_first_pass_tells_copilot_its_added_copy_is_readable(env, no_spawn, monkeypatch):
    _, by = run_review(env, monkeypatch, reviewers=("copilot", "codex", "claude", "antigravity"))
    copilot = by["copilot"]
    copy = next(d for d in flag_after(copilot["argv"], "--add-dir") if "/snapshots/" in d)
    # Right under the copy's path in the short block.
    assert f"\n  {copy}{prompts.COPY_UNLISTED}\n" in copilot["prompt"]
    assert copilot["prompt"].count(NOTE) == 1
    for other in ("codex", "claude", "antigravity"):
        assert NOTE not in by[other]["prompt"], other


def followup(env, monkeypatch, reviewers):
    """``reviewers[0]`` asks for changes on h1; the review then goes on to h2."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    for agent in reviewers:
        monkeypatch.setenv(f"FAKE_REPLY_{agent.upper()}", HIGH)
    codex = Service(bus, "codex", bus.register_session("codex"))
    tid = codex.request_review(reviewers[0], str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    for agent in reviewers:
        monkeypatch.delenv(f"FAKE_REPLY_{agent.upper()}")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    return bus, codex, tid, base, h1, commit


def test_a_follow_up_and_a_pushback_tell_copilot_too(env, no_spawn, monkeypatch):
    bus, codex, tid, base, h1, commit = followup(env, monkeypatch, ["copilot"])
    # A pushback on the same head: after SNAPSHOT_BRIEF, unindented.
    codex.send("It isn't broken: see a.txt.", thread=tid)
    codex.request_review("copilot", str(env["repo"]), base, h1, prev_head_commit_id=h1)
    run_job(bus, tid)
    pushback = calls(env)[-1]
    assert pushback["agent"] == "copilot" and "--resume" in pushback["argv"]
    assert prompts.COPY_UNLISTED.replace("\n  ", "\n") in pushback["prompt"]
    assert pushback["prompt"].count(NOTE) == 1
    # A follow-up to a new head: in FOLLOWUP_TOP's copy line.
    h2 = commit("two\n")
    codex.send("copilot-1: fixed.", thread=tid)
    codex.request_review("copilot", str(env["repo"]), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    later = calls(env)[-1]
    assert later["agent"] == "copilot" and "--resume" in later["argv"]
    copy = next(d for d in flag_after(later["argv"], "--add-dir") if "/snapshots/" in d)
    assert f"\n  {copy}{prompts.COPY_UNLISTED}\n  Read files there" in later["prompt"]
    assert later["prompt"].count(NOTE) == 1


def test_other_reviewers_follow_ups_are_unchanged(env, no_spawn, monkeypatch):
    bus, codex, tid, base, h1, commit = followup(env, monkeypatch, ["claude"])
    h2 = commit("two\n")
    codex.send("claude-1: fixed.", thread=tid)
    codex.request_review("claude", str(env["repo"]), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    later = calls(env)[-1]
    assert later["agent"] == "claude" and "--resume" in later["argv"]
    assert "Read files there, not from the working copy." in later["prompt"]  # the copy line it shares
    assert all(NOTE not in c["prompt"] for c in calls(env))
