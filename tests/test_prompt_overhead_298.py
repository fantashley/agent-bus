"""#297, #298 and #294's prompt items: what a reviewer may run is stated once, in the Rules; a
progress note at the start and at check-ins, with no time estimate; the verdict format once, at
the end, with where a changed open finding goes and when "earlier" is left out."""
import json
import re

from agent_bus import prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker, verdict_format

from test_peer_commands import opt_in, run_review
from test_read_repos import calls
from test_review_rounds import git_repo, run_job


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def rules(prompt: str) -> str:
    return prompt[prompt.index("Rules:"):prompt.index("Repository:")]


def test_a_turn_that_may_run_commands_states_it_once_in_the_rules(env, no_spawn, monkeypatch):
    opt_in(env)
    _, by = run_review(env, monkeypatch)
    codex, claude = by["codex"]["prompt"], by["claude"]["prompt"]
    # codex may run commands: the permission is the Rules line, and the blanket read-only rule is gone.
    assert prompts.ACCESS_COMMANDS.split("{")[0] in rules(codex)
    assert "You are read-only" not in codex and "is relaxed" not in codex
    # Which checks it may run: once, in the short block (#343).
    assert flat(codex).count("never the whole test suite") == 1 and "whole test suite" not in rules(codex)
    assert "\n- Working directory: a writable copy of the head" in codex
    # claude can't: the plain rule, and nothing about running commands.
    assert prompts.ACCESS_READ_ONLY in rules(claude) and "targeted checks" not in claude
    assert "where you may run" not in claude


def test_a_resumed_pass_that_may_run_commands_gets_the_short_permission(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    c = calls(env)[-1]
    assert "resume" in c["argv"]
    # No Rules list in a resumed prompt, so the permission comes with the copy, once.
    # Since #339 the copy, the limits, PATH and network together in the short block at the top.
    brief = prompts.FOLLOWUP_COPY_COMMANDS.format(path=c["cwd"], network=prompts.PEER_COMMANDS_NET_BRIEF,  # (codex-1)
                                                  tools=prompts.COMMANDS_TOOLS_NONE_BRIEF)
    assert c["prompt"].count(brief) == 1 and c["prompt"].index(brief) < c["prompt"].index("```diff")
    # One description of the copy (#304): writable, and no "read-only" for it, nor a moved note.
    assert "read-only copy" not in c["prompt"] and "has moved to /" not in c["prompt"]
    assert "rm -f" not in c["prompt"] and "Rules:" not in c["prompt"]


def test_progress_notes_carry_no_time_estimate():
    for text in (prompts.TIME_LIMIT, prompts.FIRST_TOP, prompts.CHECKIN):
        assert "Progress: <what is done>; <what is left>" in flat(text)
        assert "minutes left\"" not in text and "each batch" not in text


def test_the_verdict_format_is_stated_once_at_the_end(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]["prompt"]
    # The full format once, at the end; since #325 a compact example in the short block points there.
    short = first[first.index("This pass, in short:"):first.index("Severity, and what blocks")]
    assert short.count('"findings"') == 1 and 'Its rules are the last\n  section, "=== VERDICT FORMAT ===".' in short
    assert first.count('"findings"') == 3 and first.count("for a whole file") == 1
    assert first.index("for a whole file") > first.index("```diff")
    h2 = commit("two\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    # The statuses are explained once, at the end (since #348 in the checklist); the lead's example
    # (#325) names them and points there.
    assert p.index('"withdrawn" (removed') > p.index("```diff") and p.count('"withdrawn" (removed') == 1
    assert p.count('by the cases under "Which field goes where" below') == 1  # since #432


def test_a_changed_open_finding_and_an_omitted_earlier_are_spelled_out():
    text = flat(verdict_format({"codex-1": {"id": "codex-1"}}, brief=True))
    assert "if its wording or location changed on this head, give the new ones on the entry" in text
    assert ('Still blocking: "earlier" only, with "id", "note" and "status": "still_blocking". It may add "comment", '
            '"file" with "line" (always both: a "line" without its "file" is ignored)') in text
    assert ('Severity changed (downgraded to low, say): "findings" only, with its "id", its new "severity", "file", '
            '"line" and "comment"; no "earlier" entry.') in text
    assert '"earlier": [], "findings": [{"id": "codex-1", ' in text  # the worked case (#422)
    assert prompts.VERDICT_NONE_OPEN not in verdict_format({"codex-1": {"id": "codex-1"}})
    # Nothing open: "earlier" is left out, said on a follow-up, not on a first pass.
    assert prompts.VERDICT_NONE_OPEN in verdict_format({}, brief=True)
    assert prompts.VERDICT_NONE_OPEN in verdict_format({}, followup=True)
    assert prompts.VERDICT_NONE_OPEN not in verdict_format({})


def test_an_approved_reviewers_follow_up_says_earlier_is_left_out(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    assert prompts.VERDICT_NONE_OPEN not in calls(env)[-1]["prompt"]
    h2 = commit("two\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    # Resumed: said in the checklist (#348), with the approval's framing.
    p = calls(env)[-1]["prompt"]
    assert prompts.FOLLOWUP_FIELDS_NONE_OPEN in p and "Prior low findings need no entry" in p
