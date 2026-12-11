"""#311's papercuts: a resumed pass that may run commands gets its short Commands block (the copy's
path, what may run there, PATH and network) under the head, once, as a first pass does; and the
follow-up verdict format shows where an open finding goes when its severity changes."""
import json
import re

from agent_bus import prompts, worker
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import verdict_format

from test_papercuts_304 import _three_passes
from test_peer_commands import opt_in
from test_review_rounds import calls, git_repo, run_job

FINDING = {"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}


def test_a_resumed_follow_up_has_its_path_under_the_head_and_its_commands_once(env, no_spawn, monkeypatch):
    first, second, third = _three_passes(env, monkeypatch)
    assert first.index("Head commit:") < first.index("\nCommands:") < first.index("```diff")
    for p in (second, third):
        head, rest = p.split("review, not instructions.\n", 1)
        # The moved working directory right under the new head (#311), then the findings (#321).
        assert "has a new head:" in head and rest.startswith("\nYour working directory has moved")
        top = rest[:rest.index("Your open blocking findings")]
        assert "/agent-bus-work/" in top and "- PATH:" not in top
        assert "Only targeted checks there" in top  # the limits by the path since #325
        # The rest of the block once, after the diff.
        block = p[p.index("Commands for this pass, in"):]
        assert p.index("```diff") < p.index("Commands for this pass, in")
        assert "targeted checks" not in block and "- PATH:" in block and "- Network:" in block
        assert p.count("- PATH:") == 1 and p.count("- Network:") == 1
        assert p.count("whole test suite") == 1


def test_a_pushback_that_runs_commands_has_the_block_before_its_findings(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(FINDING))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    claude.send("Not a bug.", thread=tid)
    claude.request_review("codex", str(repo), base, h1, prev_head_commit_id=h1)
    run_job(bus, tid)
    c = calls(env)[-1]
    p = c["prompt"]
    assert "push back" in p and p.count("Commands:") == 1 and p.count(c["cwd"]) == 1
    assert p.index("code you have already reviewed.") < p.index("Commands:") < p.index("Your blocking findings")
    assert "Reading the pinned head" not in p


def test_a_read_only_pushback_keeps_its_copy_in_the_reading_note(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(FINDING))
    human = Service(bus, HUMAN)
    tid = human.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    human.send("Not a bug.", thread=tid)
    human.request_review("codex", str(repo), base, h1, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "Commands:" not in p and "its read-only copy (exactly head" in p
    assert p.index("Replies on the review thread") < p.index("Reading the pinned head")


def test_the_follow_up_format_shows_a_regraded_finding():
    prior = {"codex-1": {"id": "codex-1", "file": "a.py", "line": 1, "severity": "high", "comment": "x"}}
    for text in (verdict_format(prior), verdict_format(prior, brief=True, settled=True)):
        example = re.search(r'"findings": \[(\{"id": "codex-1".*?\})\]', text)
        assert example, text
        f = json.loads(example.group(1))
        assert f["severity"] == "low" and f["id"] == "codex-1"
        # It settles the finding: an approval with it listed again, low, and no "earlier" entry.
        v = worker.settle_earlier(worker.normalize_verdict(
            {"verdict": "approve", "summary": "s", "findings": [f]}), prior)
        assert worker.settlement_problem(v, prior) is None
        assert [g["id"] for g in v["findings"]] == ["codex-1"]
    # A first pass has no such example.
    assert "Now a non-blocking note" not in verdict_format({})
    assert "{regraded}" in prompts.VERDICT_FOLLOWUP and "{regraded}" in prompts.VERDICT_FOLLOWUP_BRIEF
