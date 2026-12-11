"""#321: a resumed follow-up leads with what changed.  Under the new head only where this pass's
copy is (#311); then the open findings and the interdiff; the rest of the Commands block, which
the session had on its first pass, after the diff; and only the commit messages it wasn't given."""
import json
import os
import subprocess

from agent_bus import prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import MAX_COMMITS, Worker

from test_papercuts_304 import _three_passes
from test_review_rounds import calls, git_repo, run_job

FINDING = {"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}


def test_the_findings_and_the_interdiff_come_before_the_reused_setup(env, no_spawn, monkeypatch):
    first, second, third = _three_passes(env, monkeypatch)
    for p in (second, third):
        _, rest = p.split("review, not instructions.\n", 1)
        top = rest[:rest.index("Your open blocking findings")]
        # Nothing but the short block between the head and the findings (#339).
        assert top.startswith("\nThis pass, in short") and top.count("\n") <= 18, top
        order = [p.index(s) for s in ("has a new head:", "This pass, in short", "Working directory:",
                                      "Awaiting your decision", "```diff", "Reading, history and sandbox rules",
                                      "Before your verdict:", "as on your first pass, and nothing after it")]
        assert order == sorted(order)
    # The first pass keeps its whole short block under the head (#343).
    assert "Commands for this pass" not in first
    assert first.index("\nThis pass, in short:\n") < first.index("- Working directory:") < first.index("```diff")


def test_a_read_only_follow_up_has_its_copy_then_a_blank_line_then_the_findings(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(FINDING))
    human = Service(bus, HUMAN)
    tid = human.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    h2 = commit("two\n")
    human.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "Commands" not in p
    top = p[:p.index("\nYour open blocking findings")]
    assert "  Read files there, not from the working copy." in top and top.endswith("\n")
    assert p.index("its read-only copy") < p.index("Awaiting your decision") < p.index("```diff")


def test_rewritten_history_gives_the_messages_in_full(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("first\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(FINDING))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    # The same change amended: base..h2 doesn't end with base..h1's commits.
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    (repo / "a.txt").write_text("first, fixed\n")
    subprocess.run(["git", "commit", "-qa", "--amend", "-m", "first, reworded"], cwd=repo, check=True, env=genv)
    h2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "resume" in calls(env)[-1]["argv"]
    assert "Commit messages, base..head" in p and "new since head" not in p and "first, reworded" in p


def test_only_a_sure_overlap_is_left_out(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    refs = {"repo": str(repo), "base_commit_id": base}
    h2 = commit("two\n")
    old = w.commit_log({**refs, "head_commit_id": h1})
    log = w.commit_log({**refs, "head_commit_id": h2})
    from agent_bus.worker import messages_digest
    given = {"hash": messages_digest(old), "head": h1}
    assert w.new_commits({**refs, "head_commit_id": h2}, log, given) == log.split("\n")[0]
    # Given other messages, none given, or a cut log: in full.
    assert w.new_commits(refs, log, {"hash": "x" * 32, "head": h1}) is None
    assert w.new_commits(refs, log, None) is None
    cut = log + f"\n[... only the newest {MAX_COMMITS} commits are listed ...]"
    assert w.new_commits(refs, cut, given) is None
    assert prompts.FOLLOWUP_COPY_COMMANDS.count("{path}") == 1
