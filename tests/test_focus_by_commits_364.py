"""#364: on a first pass the requester's focus comes right after the commit messages, labelled as an
addition to them, and once (codex in t-8e4068 and t-80beab: the commit message, focus, testing and
evidence said the same things); a pass with earlier activity keeps it where review_notes puts it."""
from agent_bus.db import HUMAN
from agent_bus.service import Service

from test_followup_top_339 import HIGH
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

FOCUS = "Must keep `frobnicate` idempotent."
LABEL = "Focus from claude: what to check, in addition to the commit messages"


def test_a_first_pass_shows_the_focus_after_the_commit_messages(env, no_spawn, monkeypatch):
    base, commit = git_repo(env["repo"])
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    claude = Service(env["bus"], "claude", env["bus"].register_session("claude"))
    tid = claude.request_review("codex", str(env["repo"]), base, head, focus=FOCUS, testing="pytest: 3 passed",
                                evidence=[{"title": "Issue", "text": "the issue's text"}])["thread"]["id"]
    run_job(env["bus"], tid)
    p = calls(env)[-1]["prompt"]
    assert p.count(FOCUS) == 1 and "Note from claude" not in p
    order = [p.index(s) for s in ("Commit messages, base..head", LABEL, "Testing done on head", "Evidence attached",
                                  "Diff from base to head")]
    assert order == sorted(order)
    assert "\n\n\nDiff from base" not in p  # the empty {focus} slot leaves one blank line


def test_without_focus_nothing_is_labelled(env, no_spawn, monkeypatch):
    base, commit = git_repo(env["repo"])
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    tid = Service(env["bus"], HUMAN).request_review("codex", str(env["repo"]), base, commit("one\n"))["thread"]["id"]
    run_job(env["bus"], tid)
    p = calls(env)[-1]["prompt"]
    assert "Focus from" not in p and "Note from" not in p


def test_a_fresh_pass_after_earlier_activity_keeps_the_focus_with_the_notes(env, no_spawn, monkeypatch):
    bus = env["bus"]
    base, commit = git_repo(env["repo"])
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(env["repo"]), base, h1, focus=FOCUS)["thread"]["id"]
    run_job(bus, tid)
    assert LABEL in calls(env)[-1]["prompt"]
    # A fresh session (its saved one is gone) on the next head: the earlier activity is quoted.
    bus.conn.execute("DELETE FROM thread_sessions")
    bus.conn.execute("DELETE FROM peer_sessions")
    h2 = commit("two\n")
    claude.send(body="codex-1: fixed.", thread=tid)
    claude.request_review("codex", str(env["repo"]), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert LABEL not in p and "Earlier activity on this review thread" in p and FOCUS in p
