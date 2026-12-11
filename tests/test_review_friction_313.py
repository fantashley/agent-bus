"""#313: the first-pass checklist ahead of the history and the diff, no "Earlier verdicts ... are
below" with none below, a follow-up's unchanged focus not reposted, prior low findings needing no
entry, Copilot's numbered-citation tip, and a bare debrief refusal recorded as a notice."""
import json
import re

import pytest

from agent_bus import prompts
from agent_bus.db import BusError
from agent_bus.service import Service
from agent_bus.worker import verdict_format

from test_debrief import reviewed
from test_peer_commands import run_review
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

FOCUS = "Acceptance: `count_frames` counts every frame once."
HIGH = json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]})


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def two_reviewers(env, monkeypatch, reviewers=("codex", "copilot")):
    """codex asks for changes on h1; the follow-up to h2 repeats the focus."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review(None, str(repo), base, h1, reviewers=list(reviewers), focus=FOCUS)["thread"]["id"]
    run_job(bus, tid)
    monkeypatch.delenv("FAKE_REPLY_CODEX")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    return bus, claude, tid, base, h1, commit


def test_the_first_pass_checklist_comes_before_the_history_and_the_diff(env, no_spawn, monkeypatch):
    bus, claude, tid, *_ = two_reviewers(env, monkeypatch)
    first = calls(env)[0]["prompt"]
    severity = first.index("Severity, and what blocks approval:")
    assert severity < first.index("This is your first pass") < first.index("Changed files") < first.index("```diff")
    assert first.index("This pass, in short:") < severity
    assert "correctness bugs first, then risky design choices; skip style nits unless asked" in flat(first)
    assert first.count("Review for correctness bugs first") == 0  # folded into the short block
    assert first.rindex('"findings"') > first.index("```diff")  # the verdict format stays last


def test_earlier_verdicts_are_promised_only_when_there_are_some(env, no_spawn, monkeypatch):
    bus, claude, tid, base, h1, commit = two_reviewers(env, monkeypatch)
    assert "Earlier verdicts from the others" not in calls(env)[0]["prompt"]  # codex, first of all
    h2 = commit("two\n")
    claude.send("codex-1: fixed.", thread=tid)
    claude.request_review(None, str(env["repo"]), base, h2, reviewers=["codex", "copilot"], prev_head_commit_id=h1)
    run_job(bus, tid)
    copilot = next(c for c in calls(env) if c["agent"] == "copilot")["prompt"]
    assert "Earlier verdicts from the others and claude's replies are below" in copilot  # codex's is there


def test_an_unchanged_focus_is_not_posted_again(env, no_spawn, monkeypatch):
    bus, claude, tid, base, h1, commit = two_reviewers(env, monkeypatch)
    h2 = commit("two\n")
    res = claude.request_review(None, str(env["repo"]), base, h2, reviewers=["codex", "copilot"],
                                prev_head_commit_id=h1, focus="  " + FOCUS + "\n")
    assert "focus not posted again" in res["focus"]
    bodies = [m["body"] for m in bus.history(tid)["messages"] if m["sender"] == "claude"]
    assert not any(FOCUS in b for b in bodies)
    run_job(bus, tid)
    copilot = next(c for c in calls(env) if c["agent"] == "copilot")["prompt"]
    assert copilot.count(FOCUS) == 1  # the opening note only
    # Left out, then changed: the new one is posted, and compared with the last one given.
    h3 = commit("three\n")
    current = bus.thread(tid)["refs"]["head_commit_id"]
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    res = claude.request_review(None, str(env["repo"]), base, h3, reviewers=["codex", "copilot"],
                                prev_head_commit_id=current, focus="New criteria.")
    assert "focus" not in res
    assert any(m["body"] == "New criteria." for m in bus.history(tid)["messages"])


def test_a_repeated_focus_is_no_pushback_evidence(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1, focus=FOCUS)["thread"]["id"]
    run_job(bus, tid)
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h1, prev_head_commit_id=h1, focus=FOCUS)
    assert e.value.code == "CHANGES_REQUESTED"
    # A new focus still pushes back.
    claude.request_review("codex", str(repo), base, h1, prev_head_commit_id=h1, focus="It isn't broken: see a.txt.")
    assert any(m["body"] == "It isn't broken: see a.txt." for m in bus.history(tid)["messages"])


def test_a_single_reviewers_follow_up_skips_a_repeated_focus(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1, focus=FOCUS)["thread"]["id"]
    run_job(bus, tid)
    h2 = commit("two\n")
    res = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1, focus=FOCUS)
    assert "focus not posted again" in res["focus"]
    assert not any(FOCUS in m["body"] for m in bus.history(tid)["messages"] if m["sender"] == "claude")


def test_prior_low_findings_need_no_entry():
    for text in (verdict_format({"codex-1": {"id": "codex-1"}}), verdict_format({"codex-1": {"id": "codex-1"}},
                                                                                   brief=True),
                 verdict_format({}, followup=True)):
        assert "prior low findings need no entry, whether fixed or still present" in flat(text).lower()
    assert "prior low findings" not in verdict_format({}).lower()  # a first pass has none


def test_copilot_is_told_how_to_get_line_numbers(env, no_spawn, monkeypatch):
    _, by = run_review(env, monkeypatch, reviewers=("copilot", "codex"))
    by = {a: c["prompt"] for a, c in by.items()}
    assert prompts.SEARCH_LINES in by["copilot"] and prompts.SEARCH_LINES not in by["codex"]


def test_a_bare_debrief_refusal_is_a_notice_and_can_be_asked_again(env, no_spawn, monkeypatch):
    svc, tid, _ = reviewed(env, "codex")
    bus = env["bus"]
    monkeypatch.setenv("FAKE_DEBRIEF_CODEX", "I'm sorry, but I cannot assist with that request.")
    svc.debrief(tid)
    run_job(bus, tid)
    msgs = bus.history(tid)["messages"]
    assert not [m for m in msgs if m["kind"] == "debrief"]
    notice = msgs[-1]
    assert notice["sender"] == "system" and "was a bare refusal" in notice["body"]
    assert "cannot assist" not in notice["body"]  # the peer's text stays out of a system notice
    monkeypatch.setenv("FAKE_DEBRIEF_CODEX", "The interdiff was clear; nothing else got in the way.")
    svc.debrief(tid)  # not DEBRIEF_USED
    run_job(bus, tid)
    assert [m["body"] for m in bus.history(tid)["messages"] if m["kind"] == "debrief"] == [
        "The interdiff was clear; nothing else got in the way."]


def test_a_fresh_session_still_gets_the_focus_in_force():
    """codex-1: a repeated focus isn't posted, so a fresh single-reviewer prompt shows it itself."""
    from agent_bus.worker import Worker
    t = {"initiator": "claude"}
    refs = {"focus": None, "last_focus": FOCUS, "heads": ["a" * 40, "b" * 40]}
    out = Worker.review_notes(t, refs, "#4 [message] round 1 from claude:\nfixed it", None)
    assert "Focus from claude, as last given" in out and FOCUS in out
    # Not twice when a note already carries it, nor next to the same opening note.
    out = Worker.review_notes(t, refs, f"#4 [message] round 1 from claude:\n{FOCUS}", None)
    assert "as last given" not in out
    out = Worker.review_notes(t, {**refs, "reviewers": ["codex"], "opening_focus": FOCUS}, "#4 x", None)
    assert out.count(FOCUS) == 1
    # No notes yet: the plain note, as before.
    assert FOCUS in Worker.review_notes(t, refs, "", None)


def test_a_review_from_before_313_reposts_as_it_did(env, no_spawn, monkeypatch):
    """codex-2: with no last_focus, a given focus is posted (and tracked from then on)."""
    bus, claude, tid, base, h1, commit = two_reviewers(env, monkeypatch)
    refs = bus.thread(tid)["refs"]
    refs.pop("last_focus")
    bus.set_thread(tid, refs=json.dumps(refs))
    h2 = commit("two\n")
    res = claude.request_review(None, str(env["repo"]), base, h2, reviewers=["codex", "copilot"],
                                prev_head_commit_id=h1, focus=FOCUS)
    assert "focus" not in res and any(m["body"] == FOCUS for m in bus.history(tid)["messages"])
    assert bus.thread(tid)["refs"]["last_focus"] == FOCUS


def test_only_a_refusal_with_no_reason_is_dropped_from_a_debrief():
    from agent_bus.worker import bare_refusal
    for text in ("I'm sorry, but I cannot assist with that request.", "Sorry. I can't help with that.",
                 "I can't help with this. Let me know if there's anything else."):
        assert bare_refusal(text), text
    for text in ("I cannot help with the review because every file read returned permission denied.",
                 "The prompts were clear.", "I can't help noticing the diff was long."):
        assert not bare_refusal(text), text
