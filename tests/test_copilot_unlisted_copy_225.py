"""#225: Copilot's environment summary doesn't list the review's copy of the head, which it gets
with --add-dir, so its review prompts say the copy is readable; other reviewers' don't change.
Copilot now runs in a full copy (``snapshot_cwd``), as codex does, and gets no note there; it
still gets the copy as an added directory where it stays in the checkout (a sparse copy, or a
checkout path with the PATH separator), which ``in_checkout`` stands in for."""
import json
import os

import pytest

from agent_bus import prompts
from agent_bus import snapshot
from agent_bus.peers import ADAPTERS
from agent_bus.service import Service

from test_peer_commands import run_review
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

HIGH = json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]})
NOTE = "Your environment summary may not list this copy"


def flag_after(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]


@pytest.fixture
def in_checkout(monkeypatch):
    """A Copilot turn that stays in the checkout with the copy added."""
    monkeypatch.setattr(ADAPTERS["copilot"], "snapshot_cwd", False)


def test_a_first_pass_tells_copilot_its_added_copy_is_readable(env, no_spawn, monkeypatch, in_checkout):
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


def test_a_follow_up_and_a_pushback_tell_copilot_too(env, no_spawn, monkeypatch, in_checkout):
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
    assert prompts.FOLLOWUP_COPY_CWD not in later["prompt"]  # it stays in the checkout


def test_other_reviewers_follow_ups_are_unchanged(env, no_spawn, monkeypatch):
    bus, codex, tid, base, h1, commit = followup(env, monkeypatch, ["claude"])
    h2 = commit("two\n")
    codex.send("claude-1: fixed.", thread=tid)
    codex.request_review("claude", str(env["repo"]), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    later = calls(env)[-1]
    assert later["agent"] == "claude" and "--resume" in later["argv"]
    assert "Read files there, not from the working copy." in later["prompt"]  # the copy line it shares
    assert prompts.FOLLOWUP_COPY_CWD not in later["prompt"]
    assert all(NOTE not in c["prompt"] for c in calls(env))


def test_copilot_in_the_copy_resumes_there_with_no_note(env, no_spawn, monkeypatch):
    """Copilot's review turns run in the full copy of each head, so relative paths read it
    (#313); a resumed follow-up passes -C with the new head's copy, or its session would go
    on in the earlier pass's copy, deleted by then (live probe, 1.0.125)."""
    bus, codex, tid, base, h1, commit = followup(env, monkeypatch, ["copilot"])
    first = [c for c in calls(env) if c["agent"] == "copilot"][-1]
    p1 = str(snapshot.root() / tid / h1)
    assert first["cwd"] == os.path.realpath(p1) and flag_after(first["argv"], "-C") == [p1]
    assert "/snapshots/" not in " ".join(flag_after(first["argv"], "--add-dir"))
    assert "relative paths and searches read the head" in first["prompt"] and NOTE not in first["prompt"]
    h2 = commit("two\n")
    codex.send("copilot-1: fixed.", thread=tid)
    codex.request_review("copilot", str(env["repo"]), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    later = calls(env)[-1]
    p2 = str(snapshot.root() / tid / h2)
    assert later["agent"] == "copilot" and "--resume" in later["argv"]
    assert later["cwd"] == os.path.realpath(p2) and flag_after(later["argv"], "-C") == [p2]
    assert "/snapshots/" not in " ".join(flag_after(later["argv"], "--add-dir"))
    assert p2 in later["prompt"] and NOTE not in later["prompt"]
    # Resumed there, it still read by absolute paths (#401's rerun): the copy line says it moved.
    assert f"{prompts.FOLLOWUP_COPY_GONE}{prompts.FOLLOWUP_COPY_CWD}\n- Time:" in later["prompt"]
    assert later["prompt"].count(prompts.FOLLOWUP_COPY_CWD) == 1
    assert prompts.FOLLOWUP_COPY_CWD not in first["prompt"]  # a first pass: only the resumed follow-up


def test_codex_in_its_copy_gets_no_cwd_note(env, no_spawn, monkeypatch):
    """Only Copilot's resumed follow-up names the move (#313): codex's runs in its copy too."""
    bus, codex, tid, base, h1, commit = followup(env, monkeypatch, ["claude"])
    claude = Service(bus, "claude", bus.register_session("claude"))
    h2 = commit("two\n")
    tid2 = claude.request_review("codex", str(env["repo"]), base, h1)["thread"]["id"]
    run_job(bus, tid2)
    claude.send("codex-1: fixed.", thread=tid2)
    claude.request_review("codex", str(env["repo"]), base, h2, prev_head_commit_id=h1, thread=tid2)
    run_job(bus, tid2)
    later = calls(env)[-1]
    assert later["agent"] == "codex" and later["cwd"] == os.path.realpath(snapshot.root() / tid2 / h2)
    assert "This pass, in short" in later["prompt"] and prompts.FOLLOWUP_COPY_CWD not in later["prompt"]
