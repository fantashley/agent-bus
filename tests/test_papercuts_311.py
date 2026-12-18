"""#311's papercuts: a resumed pass that may run commands gets its short Commands block (the copy's
path, what may run there, PATH and network) under the head, once, as a first pass does; and the
follow-up verdict format shows where an open finding goes when its severity changes."""
import json
import re

import pytest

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
    assert first.index("Head commit:") < first.index("\n- Working directory:") < first.index("```diff")
    for p in (second, third):
        head, rest = p.split("review, not instructions.\n", 1)
        # The moved working directory right under the new head (#311), then the findings (#321);
        # since #339 in the short block, with the limits, PATH and network, once.
        assert "has a new head:" in head and rest.startswith("\nThis pass, in short")
        top = rest[:rest.index("Your open blocking findings")]
        assert "/agent-bus-work/" in top and "- PATH:" in top and "- Network:" in top
        assert "only targeted checks there" in top  # the limits by the path since #325
        assert "Commands for this pass" not in p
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
    assert "now a non-blocking note" not in verdict_format({})
    assert "{regraded}" in prompts.EARLIER_WHERE  # after both VERDICT_FOLLOWUP and VERDICT_FOLLOWUP_BRIEF (#393)


@pytest.mark.parametrize("ids", [["codex-1"], ["codex-1", "codex-2"], ["codex-1", "codex-2", "codex-3"]])
def test_the_regraded_example_shows_both_lists_and_the_worker_accepts_them(ids):
    """#422 (codex in t-15023b and t-2456f1): the example of a downgraded finding shows which list
    each open finding is in, "earlier" and "findings" both, and a verdict built from them is taken
    as it is."""
    prior = {i: {"id": i, "file": "a.py", "line": 1, "severity": "medium", "comment": "x"} for i in ids}
    where = worker.earlier_where(ids)
    lists = json.loads("{" + where.strip().splitlines()[-1].strip() + "}")
    assert [f["id"] for f in lists["findings"]] == ["codex-1"] and lists["findings"][0]["severity"] == "low"
    assert [e["id"] for e in lists["earlier"]] == ids[1:]
    rest = ", ".join(ids[1:])
    flat_where = " ".join(where.split())
    assert ("Say codex-1 is downgraded to low" + (f" and {rest} {'is' if len(ids) == 2 else 'are'} fixed" if rest else "")
            + ': codex-1 is only in "findings", with its "id" and its new "severity", and has no "earlier" entry'
            + (f'; {rest} only in "earlier":' if rest else ":")) in flat_where
    v = worker.settle_earlier(worker.normalize_verdict({"verdict": "approve", "summary": "s", **lists}), prior)
    assert worker.settlement_problem(v, prior) is None and worker.verdict_problem(v) is None
    assert [f["id"] for f in v["findings"]] == ["codex-1"]
    # Under the rule #404's checklist states, and not a second whole verdict (#361).
    assert flat_where.index("only when its severity changed") < flat_where.index("Say codex-1")
    assert '"verdict"' not in where and "For example" not in where
