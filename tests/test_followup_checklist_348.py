"""#348: a resumed follow-up ends with one short checklist after the diff, in place of the converge
rules, the severity rules and the verdict format its session had on its first pass (codex in
t-8b7bf0 and t-be5c5e); what it can't have had stays (how to settle its open findings, the
long-review warning, the review-only note, the format label).  A fresh session keeps the full text,
and #341's double blank line before the verdict format is gone."""
import json
from pathlib import Path

import pytest

from agent_bus import headprompts, peers, prompts, worker
from agent_bus.service import Service

from test_agy_commands_17 import offline
from test_peer_commands import opt_in
from test_read_repos import calls
from test_review_convergence import set_config
from test_review_rounds import git_repo, run_job

HIGH = json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]})
OK = json.dumps({"verdict": "approve", "summary": "s", "findings": []})
# Rules the checklist stands for, in the old tail's words.
OLD_RULES = ("This is a follow-up pass", prompts.SEVERITY_BRIEF, prompts.VERDICT_BRIEF,
             '"fixed": it ships with a correction', "For example, closing")


def text(c: dict) -> str:
    p = c.get("prompt") or c["argv"][-1]
    return p[p.index("The change you reviewed earlier"):] if "The change you reviewed earlier" in p else p


def passes(env, monkeypatch, agent="codex", reply=HIGH, n=2, **request):
    """``n`` passes of ``agent`` on new heads; the prompts of each."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    heads = [commit("one\n")]
    monkeypatch.setenv(f"FAKE_REPLY_{agent.upper()}", reply)
    who = "codex" if agent == "claude" else "claude"
    me = Service(bus, who, bus.register_session(who, env={}))
    tid = me.request_review(agent, str(repo), base, heads[0], **request)["thread"]["id"]
    run_job(bus, tid)
    out = [text(calls(env)[-1])]
    for i in range(n - 1):
        heads.append(commit(f"v{i}\n"))
        me.request_review(agent, str(repo), base, heads[-1], prev_head_commit_id=heads[-2], **request)
        run_job(bus, tid)
        out.append(text(calls(env)[-1]))
    env["tid"] = tid
    return out


@pytest.mark.parametrize("agent", ["codex", "claude", "antigravity"])
def test_a_resumed_follow_up_ends_with_the_checklist(env, no_spawn, monkeypatch, agent):
    opt_in(env)
    if agent == "antigravity":
        offline(env)
        monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    first, second = passes(env, monkeypatch, agent)
    tail = second[second.index("```diff"):]
    lines = [ln for ln in tail.splitlines() if ln.startswith("- ")]
    assert [ln.split()[1] for ln in lines] == ["Settle", "New", "Severity:", "Verdict:"]
    assert f"Settle each open finding ({agent}-1)" in tail and '"pre_existing": true' in tail
    for old in OLD_RULES:
        assert old not in second, old
    # The format label stays, right after the checklist, with one blank line and none doubled.
    assert tail.index("Before your verdict:") < tail.index("\n\n(Verdict format v")
    assert "\n\n\n" not in second
    # A first pass has the full text.
    assert prompts.VERDICT_FORMAT in first and prompts.SEVERITY in first
    assert "Before your verdict:" not in first


def test_a_third_pass_has_the_short_settling_rules(env, no_spawn, monkeypatch):
    from test_papercuts_304 import _three_passes
    _, second, third = _three_passes(env, monkeypatch)
    assert prompts.FOLLOWUP_SETTLE.split("{")[0] in second and "as your last verdict did" not in second
    assert prompts.FOLLOWUP_SETTLE_BRIEF.split("{")[0] in third and '"pre_existing": true' not in third
    assert len(third) < len(second)


def test_after_an_approval_the_checklist_says_what_moved_the_head(env, no_spawn, monkeypatch):
    _, second = passes(env, monkeypatch, reply=OK)
    tail = second[second.index("```diff"):]
    assert "- You approved this change at" in tail and "Do not re-open code you already approved" in tail
    assert prompts.FOLLOWUP_FIELDS_NONE_OPEN in tail and "Settle each" not in tail
    assert "This is a follow-up pass" not in second and "\n\n\n" not in second


def test_the_long_review_warning_and_the_review_only_note_stay(env, no_spawn, monkeypatch):
    set_config(env, review_followup_budget=1)
    *_, third = passes(env, monkeypatch, n=3, review_only=True)
    tail = third[third.index("```diff"):]
    order = ["Before your verdict:", "This review has run long", prompts.REVIEW_ONLY.strip()[:40],
             "(Verdict format v"]
    assert [tail.index(s) for s in order] == sorted(tail.index(s) for s in order)
    assert "\n\n\n" not in third


def test_a_fresh_follow_up_keeps_the_full_text(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    bus.set_peer_session(tid, "codex", None)  # session lost: a fresh one
    h2 = commit("two\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "can't be resumed" in p and "Before your verdict:" not in p
    assert prompts.VERDICT_FORMAT in p and '"fixed": it ships with a correction' in p and prompts.SEVERITY in p


def test_a_head_that_edits_the_rules_gets_the_full_tail():
    """As severity_brief (#211): a reviewer of a change to these rules reads the head's text."""
    assert worker.checklist_ok()
    for name in worker.CHECKLIST_FOR:
        assert name in headprompts.NAMES
        with headprompts.using(headprompts.Active(texts={name: "Changed rules."})):
            assert not worker.checklist_ok()
        with headprompts.using(headprompts.Active(texts={name: getattr(prompts, name)})):
            assert worker.checklist_ok()


def test_a_head_with_the_old_layout_still_loads():
    """REVIEW_FOLLOWUP is head-supplied (headprompts.NAMES): #348 changed only its layout, so an
    older head's text still has the fields the installed worker fills; the checklist is installed only."""
    source = Path(prompts.__file__).read_text()
    new = "{overview}{reading}\n{converge}{severity}{budget}{time_limit}\n\n{verdict_format}\n"
    old = "{overview}{reading}\n{converge}\n{severity}\n{budget}{time_limit}\n\n{verdict_format}\n"
    assert source.count(new) == 1
    assert headprompts.parse(source.replace(new, old))["REVIEW_FOLLOWUP"].endswith(old)
    for name in ("FOLLOWUP_CHECKLIST", "FOLLOWUP_SETTLE", "FOLLOWUP_SETTLE_BRIEF", "FOLLOWUP_APPROVED"):
        assert name not in headprompts.NAMES


def test_the_checklist_keeps_the_rules_a_verdict_turns_on():
    """codex-1 and codex-2 of t-236a55: a new blocker may come from behavior a change exposes in
    unchanged code, or be a newly substantiated high; a still_blocking entry means request_changes."""
    flat = lambda s: " ".join(s.split())  # noqa: E731
    checklist = flat(prompts.FOLLOWUP_CHECKLIST)
    assert "introduced or exposed since your last pass, or is a newly substantiated high" in checklist
    assert "only on code changed" not in checklist
    assert '"still_blocking" (the verdict is then "request_changes"' in flat(prompts.FOLLOWUP_SETTLE)
    assert '"still_blocking" (then "request_changes"' in flat(prompts.FOLLOWUP_SETTLE_BRIEF)
