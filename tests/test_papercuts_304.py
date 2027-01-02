"""#304's papercuts: one description of the copy per turn type, what a command turn can't run,
the author's backticked names before plain words in the usages, discussion searches that don't
race the wall clock, and follow-ups that lead with the findings and the interdiff."""
import json
import re

from agent_bus import prompts, usages, worker
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker, verdict_format, verdict_skeleton

from test_peer_commands import opt_in, run_review
from test_read_repos import calls
from test_review_rounds import git_repo, run_job


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_a_command_turn_calls_its_copy_writable_and_a_read_only_turn_read_only(env, no_spawn, monkeypatch):
    opt_in(env)
    _, by = run_review(env, monkeypatch)
    codex, claude = by["codex"]["prompt"], by["claude"]["prompt"]
    assert "Working directory: a writable copy of the head (its files at the same relative paths, with no " \
        ".git and no untracked or ignored files), made for this pass and deleted when it ends" in flat(codex) \
        and "read-only copy" not in codex
    assert "the head's read-only copy" in claude and "writable" not in claude


def test_a_command_turn_is_told_what_it_cannot_run():
    rule = flat(prompts.FIRST_COPY_COMMANDS + prompts.COMMANDS_TOOLS_NONE)
    assert "PATH: agent-bus's, not the project's dev shell" in rule
    assert "(that Python has no pytest)" in rule and "nix develop or nix build can't reach the Nix daemon" in rule
    assert "never the whole test suite" in rule  # still no whole-suite runs
    brief = flat(prompts.COMMANDS_BLOCK_BRIEF.format(path="/c", head="h", network="",
                                                     tools=prompts.COMMANDS_TOOLS_NONE_BRIEF))
    assert "pytest may be missing; nix develop can't run here" in brief and "never the whole test suite" in brief


def test_the_authors_backticked_identifiers_rank_before_plain_words():
    # Prose words are dropped; a plain word stays, after the identifiers, wherever it was named.
    mention = usages.mentioned(["`owner` makes `worse` code; check `base_commit_id`, `db_at` and `HOME`"])
    assert mention == ["owner", "base_commit_id", "db_at", "HOME"]
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    found = [t for t in usages.terms(diff, mention) if t.kind == "mentioned"]
    assert [t.pattern for t in found] == ["base_commit_id", "db_at", "owner", "HOME"]
    assert not any(t.sharp for t in found)
    # Constants and new names keep coming first (codex-2): identifier shape only breaks ties.
    helpers = [f"old_helper_{i}" for i in range(usages.MAX_MENTIONED)]
    found = [t.pattern for t in usages.terms(diff, helpers + ["PATH_LIKE_NAME", "plain"]) if t.kind == "mentioned"]
    assert found[0] == "PATH_LIKE_NAME" and "plain" not in found and len(found) == usages.MAX_MENTIONED
    # A call or a capitalised name isn't prose (codex-1).
    assert usages.mentioned(["`make()`, `Always`, `make`, `always`"]) == ["make", "Always"]
    # A plain word only the removed lines use isn't ranked as a constant is: in render, the
    # author's identifier gets room first, though it has more hits.
    nix = ("diff --git a/m.nix b/m.nix\n--- a/m.nix\n+++ b/m.nix\n@@ -1,2 +1,1 @@\n"
           "-  x = owner.packages ++ old-thing;\n+  x = 1;\n")
    gone = {t.pattern: t for t in usages.terms(nix) if t.kind == "gone_use"}
    assert not gone["owner"].sharp and gone["old-thing"].sharp
    T = usages.Term
    u = usages.Usages(names=["owner", "base_commit_id", "plain"],
                      hits={"owner": [("a", 1, "x")], "plain": [("b", 1, "x")],
                            "base_commit_id": [("c", i, "x") for i in range(5)]})
    u.terms = {"owner": gone["owner"], "plain": T("plain", "mentioned"),
               "base_commit_id": T("base_commit_id", "mentioned")}
    assert usages._ranked(u) == ["base_commit_id", "owner", "plain"]


def test_discussion_searches_get_room_in_tests():
    assert worker.DISCUSSION_SEARCH_S >= 60  # conftest's roomy_discussion_search


def _three_passes(env, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]["prompt"]
    h2 = commit("two\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [],
                                                       "earlier": [{"id": "codex-1", "status": "still_blocking",
                                                                    "note": "Half."}]}))
    claude.send("codex-1: fixed by checking it.", thread=tid)
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    second = calls(env)[-1]["prompt"]
    h3 = commit("three\n")
    claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h2)
    run_job(bus, tid)
    return first, second, calls(env)[-1]["prompt"]


def test_a_follow_up_leads_with_the_findings_and_the_interdiff(env, no_spawn, monkeypatch):
    first, second, third = _three_passes(env, monkeypatch)
    for p in (second, third):
        top, rest = p.split("```diff")
        # The moved working directory (#311), then the findings (#321); the version comes later,
        # and the rest of the Commands block after the diff.
        assert "Working directory: this pass's writable copy" in top
        assert top.index("writable copy") < top.index("Awaiting your decision")
        assert "Verdict format: v" not in top and "read-only copy" not in p
        # Since #339 the PATH and network are in the short block at the top, with the time limit.
        assert "- PATH:" in top and "- PATH:" not in rest
        assert "earlier pass's are gone" in flat(top)
        assert "- Time: about" in top and "- Time: about" not in rest
        assert prompts.TIME_LIMIT_BRIEF.split("{")[0] not in p and "shows the latest one to the requester" not in p
    # The second pass's session hadn't settled findings before: the follow-up rules in full.
    # Since #348 both in the checklist after the diff, with the example (its ids prefilled) in the lead.
    assert 'or wrong: say why in "note"' in second and "as your last verdict did" not in second
    # The third's had: in short.
    assert 'or wrong: say why in "note"' not in third and "as your last verdict did" in third
    # Since #432 the example only on the pass whose session hadn't settled findings before.
    assert verdict_skeleton(["codex-1"]) in second and verdict_skeleton(["codex-1"]) not in third
    assert len(third) < len(second) < len(first)


def test_the_short_follow_up_rules_only_after_a_settling_verdict():
    prior = {"codex-1": {"id": "codex-1", "file": "a.py", "line": 1, "severity": "high", "comment": "x"}}
    full, short = verdict_format(prior, brief=True), verdict_format(prior, brief=True, settled=True)
    assert prompts.VERDICT_FOLLOWUP.split("{")[0] in full and "as your last" not in full
    assert "as your last" in short and len(short) < len(full) - 500
    assert verdict_format(prior, settled=True) == verdict_format(prior)  # a fresh session: in full
    assert worker.settled_before({"data": {"earlier": [{"id": "codex-1"}]}})
    assert not worker.settled_before({"data": {"earlier": []}}) and not worker.settled_before(None)


def test_a_resumed_pass_without_commands_keeps_its_read_only_copy(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}))
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    top, rest = calls(env)[-1]["prompt"].split("```diff")
    assert "its read-only copy (exactly head" in top and "writable" not in top + rest
    # Since #339 the gone copy is by the new one, at the top; how to use it after the diff.
    assert flat(prompts.FOLLOWUP_COPY_GONE) in flat(top) and prompts.SNAPSHOT_GONE not in rest
    assert prompts.SNAPSHOT_CWD in rest


def test_a_resumed_follow_up_with_no_copy_still_says_the_earlier_one_is_gone(env, no_spawn, monkeypatch):
    """codex-3: with no copy of the new head, the earlier pass's paths are still stale."""
    bus, repo = env["bus"], env["repo"]
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "max_snapshot_bytes": 0}))
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}))
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert prompts.SNAPSHOT_GONE in calls(env)[-1]["prompt"].split("```diff")[1]
