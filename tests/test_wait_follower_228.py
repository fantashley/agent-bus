"""#228: an agent following a review it didn't request (one the human started with
`agent-bus pr review`, say) gets the thread's verdicts and system notices from `wait`, once
each, its own verdicts and debrief replies included when it is one of the reviewers, and a
`next_action` phrased for a follower.  The initiator's view is unchanged."""
import time

from agent_bus.db import HUMAN, SYSTEM
from agent_bus.service import Service, review_next_action

from test_initiator_retry import fail
from test_review_rounds import git_repo, run_job

BOTH = ["codex", "antigravity"]
INITIATOR_ONLY = ("request_review", "finish_review", "prev_head_commit_id")


def initiator_mail(bus, tid, agent):
    """The rule every reader had before #228: addressed to it or the thread, not its own."""
    return [m["id"] for m in bus.history(tid)["messages"]
            if m["sender"] != agent and m["recipient"] in (None, agent)]


def follower_mail(bus, tid, agent):
    return [m["id"] for m in bus.history(tid)["messages"]
            if (m["sender"] != agent and m["recipient"] in (None, agent))
            or m["sender"] == SYSTEM or m["kind"] in ("review_verdict", "debrief")]


def read(svc, tid):
    res = svc.poll(tid, wake_quiet=True)
    return res["messages"] if res else []


def test_a_follower_of_the_humans_review_gets_its_verdicts_and_notices_once(env, no_spawn, monkeypatch):
    """A non-participant agent (any agent may read any thread; the rule stays as it was)."""
    bus, repo = env["bus"], env["repo"]
    monkeypatch.setenv("FAKE_APPROVE", "antigravity")
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    human = Service(bus, HUMAN)
    tid = human.request_review(None, str(repo), base, h1, reviewers=BOTH, review_only=True)["thread"]["id"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    early = read(claude, tid)  # what has arrived so far: the request's notices
    run_job(bus, tid)

    msgs = early + read(claude, tid)
    verdicts = [m for m in msgs if m["kind"] == "review_verdict"]
    assert [(m["from"], m["to"], m["data"]["verdict"]) for m in verdicts] == [
        ("codex", "human", "request_changes"), ("antigravity", "human", "approve")]
    assert all(m["trust"] == "peer_data" and m["body"].endswith("[/peer_data]") for m in verdicts)
    assert [m["id"] for m in msgs] == follower_mail(bus, tid, "claude")
    assert any(m["from"] == "system" and "review-only" in m["body"] for m in msgs)
    assert read(claude, tid) == []  # once each: the cursor moved past them

    nxt = claude.thread_state(tid)["next_action"]
    assert nxt.startswith(f"await_head: codex asked for changes on head {h1}") and "review-only" in nxt
    assert "the human user" in nxt and f"`agent-bus finish {tid} --reason ...`" in nxt
    assert not any(w in nxt for w in INITIATOR_ONLY), nxt
    # The human's own view is the initiator's, as before.
    assert human.thread_state(tid)["next_action"].startswith("await_head:")
    assert "request_review again" in human.thread_state(tid)["next_action"]
    # wait returns at once on a settled review, for a follower too (#208).
    assert claude.settled(tid)


def test_new_mail_after_the_cursor_and_replay(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    read(claude, tid)
    cursor = bus.last_message_id(tid)
    run_job(bus, tid)
    later = read(claude, tid)
    assert later and all(m["id"] > cursor for m in later)
    assert [m["kind"] for m in later if m["from"] == "codex"] == ["review_verdict"]
    # A replay after a message it read gives the same mail again, verdict included.
    again = claude.poll(tid, after_message_id=cursor)["messages"]
    assert [m["id"] for m in again] == [m["id"] for m in later]


def test_a_follower_that_is_a_reviewer_sees_its_own_verdicts_and_debrief(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    monkeypatch.setenv("FAKE_APPROVE", "codex,claude")
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    human = Service(bus, HUMAN)
    tid = human.request_review(None, str(repo), base, h1, reviewers=["codex", "claude"],
                               review_only=True)["thread"]["id"]
    run_job(bus, tid)
    assert bus.thread(tid)["status"] == "resolved"
    claude = Service(bus, "claude", bus.register_session("claude"))
    msgs = read(claude, tid)
    assert [(m["from"], m["data"]["verdict"]) for m in msgs if m["kind"] == "review_verdict"] == [
        ("codex", "approve"), ("claude", "approve")]
    assert any(m["from"] == "system" and m["body"].startswith("Review complete") for m in msgs)
    assert claude.thread_state(tid)["next_action"] == f"done: every required reviewer approved head {h1}"

    human.debrief(tid)
    run_job(bus, tid)
    replies = [m for m in read(claude, tid) if m["kind"] == "debrief"]
    assert sorted(m["from"] for m in replies) == ["claude", "codex"]
    assert read(claude, tid) == []


def test_the_initiators_view_is_unchanged_and_an_agents_follower_gets_its_own(env, no_spawn, monkeypatch):
    """An agent's review: the initiator's mail and next_action are what they were; another
    agent following it gets the verdicts and notices addressed to the initiator, and a
    next_action that names the initiator instead of telling it to fix."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    claude.send("FIX-NOTE: on it", thread=tid)

    mine = claude.inbox(thread=tid)["messages"]
    assert [m["id"] for m in mine] == initiator_mail(bus, tid, "claude")
    assert all(m["from"] != "claude" and "note" not in m for m in mine)
    nxt = claude.thread_state(tid)["next_action"]
    t = bus.thread(tid)
    assert nxt == review_next_action(t, bus.review_standings(tid), None)  # the initiator's phrasing
    assert nxt.startswith(f"fix: codex asked for changes on head {h1}")

    agy = Service(bus, "antigravity", bus.register_session("antigravity"))  # not a participant
    seen = read(agy, tid)
    assert [m["id"] for m in seen] == follower_mail(bus, tid, "antigravity")
    assert [(m["from"], m["to"]) for m in seen if m["kind"] == "review_verdict"] == [("codex", "claude")]
    nxt = agy.thread_state(tid)["next_action"]
    assert nxt.startswith(f"await_head: codex asked for changes on head {h1}; claude (the initiator) addresses them")
    assert not any(w in nxt for w in INITIATOR_ONLY), nxt
    # history, for both, is as it was: the whole thread.
    assert len(agy.history(tid)["messages"]) == len(bus.history(tid)["messages"])


def test_a_pr_review_follower_is_told_the_humans_command(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    url = "https://github.com/octo/widgets/pull/7"
    map_pr(bus, tid, repo)
    run_job(bus, tid)
    nxt = Service(bus, "claude", bus.register_session("claude")).thread_state(tid)["next_action"]
    assert f"`agent-bus pr update {url}` requests the follow-up" in nxt
    assert f"`agent-bus pr finish {url} --reason ...`" in nxt
    assert not any(w in nxt for w in INITIATOR_ONLY), nxt


def test_a_follower_gets_the_failure_notice_and_no_retry_call(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    fail(monkeypatch, "codex")
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    human = Service(bus, HUMAN)
    tid = human.request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    run_job(bus, tid)
    assert bus.thread(tid)["refs"]["retryable"]["reviewer"] == "codex"
    claude = Service(bus, "claude", bus.register_session("claude"))
    notice = [m for m in read(claude, tid) if m["from"] == "system"][-1]
    assert notice["to"] == "human" and "codex did not return a usable verdict" in notice["body"]
    # The notice names request_review: the follower is told it is written for the human user.
    assert "request_review" in notice["body"] and notice["trust"] == "system"
    assert notice["note"].startswith("Written for the human user, not you")
    assert [m for m in claude.history(tid)["messages"] if m["id"] == notice["id"]][0]["note"] == notice["note"]
    assert "note" not in [m for m in human.history(tid)["messages"] if m["id"] == notice["id"]][0]
    nxt = claude.thread_state(tid)["next_action"]
    assert nxt.startswith(f"stop: codex's pass at head {h1} gave no usable verdict")
    assert f"tell the human user, who can run `agent-bus resume {tid}`" in nxt
    assert not any(w in nxt for w in INITIATOR_ONLY), nxt
    assert human.thread_state(tid)["next_action"].startswith("retry:")  # the initiator's offer stands


def test_discussions_keep_their_mail_rule(env, no_spawn):
    """The follower view is for reviews: a discussion's addressed notices stay with their reader."""
    bus = env["bus"]
    tid = Service(bus, "claude", bus.register_session("claude")).start_discussion(
        "Which?", peers=["codex"])["thread"]["id"]
    bus.post(tid, SYSTEM, "for claude only", kind="status", recipient="claude")
    agy = Service(bus, "antigravity", bus.register_session("antigravity"))
    assert "for claude only" not in [m["body"] for m in read(agy, tid)]


def map_pr(bus, tid, repo):
    now = time.time()
    bus.conn.execute("INSERT INTO pr_reviews (host, repo, pr, thread_id, checkout, state, created_at, updated_at)"
                     " VALUES ('github.com', 'octo/widgets', 7, ?, ?, '{}', ?, ?)", (tid, str(repo), now, now))


def test_an_imported_pr_review_is_followed_by_its_agent_initiator_too(env, no_spawn, monkeypatch):
    """A review an agent started (the v1 skill) that `agent-bus pr import`/`--adopt` handed to
    the human user: its initiator gets the follower's view, not a retry call of its own."""
    bus, repo = env["bus"], env["repo"]
    fail(monkeypatch, "codex")
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    run_job(bus, tid)
    assert claude.thread_state(tid)["next_action"].startswith("retry:")  # not mapped: claude's own review
    map_pr(bus, tid, repo)
    nxt = claude.thread_state(tid)["next_action"]
    assert nxt.startswith("stop:") and f"tell the human user, who can run `agent-bus resume {tid}`" in nxt
    assert not any(w in nxt for w in INITIATOR_ONLY), nxt
    notice = [m for m in claude.inbox(thread=tid)["messages"] if m["from"] == "system"][-1]
    assert notice["note"].startswith("Written for the human user, not you")


def test_a_plain_inbox_keeps_its_mail_and_leaves_follower_mail_for_wait(env, no_spawn, monkeypatch):
    """inbox() with no thread keeps the old mail rule on reviews the agent follows: mail after
    a verdict (a reply addressed to it) still arrives there, and the verdict, tracked by a
    cursor of its own, still arrives once from wait(thread)."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    run_job(bus, tid)  # codex's verdict (to the human) and the bus's notices
    bus.post(tid, HUMAN, "please check this", recipient="codex")
    codex = Service(bus, "codex", bus.register_session("codex"))  # an interactive codex: a participant
    plain = [m for m in codex.inbox()["messages"] if m["thread"] == tid]
    assert [m["id"] for m in plain] == initiator_mail(bus, tid, "codex")
    assert "please check this" in [m["body"] for m in plain]
    assert all(m["kind"] != "review_verdict" and "note" not in m for m in plain)
    assert codex.inbox()["messages"] == []
    got = read(codex, tid)
    assert sorted(m["id"] for m in plain + got) == follower_mail(bus, tid, "codex")
    assert [(m["from"], m["data"]["verdict"]) for m in got if m["kind"] == "review_verdict"] == [
        ("codex", "request_changes")]
    assert read(codex, tid) == []
    # New mail of both kinds after that: each once, from the read that may give it.
    bus.post(tid, SYSTEM, "for the human", kind="status", recipient=HUMAN)
    bus.post(tid, HUMAN, "again", recipient="codex")
    assert [m["body"] for m in codex.inbox()["messages"]] == ["again"]
    assert [m["body"] for m in read(codex, tid)] == ["for the human"]


def test_cursors_after_a_follower_replay_and_on_timeout(env, no_spawn, monkeypatch):
    """A replay moves both read positions to its last message, whatever kinds it held, and the
    cursor a follower is given is the later of the two."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    run_job(bus, tid)
    verdict = [m for m in bus.history(tid)["messages"] if m["kind"] == "review_verdict"][-1]["id"]
    bus.post(tid, HUMAN, "for everyone")  # own mail only, after the verdict
    claude = Service(bus, "claude", bus.register_session("claude"))
    again = claude.poll(tid, after_message_id=verdict)["messages"]
    assert [m["body"] for m in again] == ["for everyone"]
    assert read(claude, tid) == []  # the verdict it said it had seen isn't delivered again
    # Follower-only mail last: the timeout's cursor is past it, not back at the own mail.
    bus.post(tid, SYSTEM, "for the human", kind="status", recipient=HUMAN)
    last = read(claude, tid)[-1]["id"]
    assert claude.wait_timeout(tid)["cursor"] == last
    assert claude.inbox(thread=tid)["cursor"] == last
    # And a fresh session replaying only follower-only mail doesn't get older own mail again.
    other = Service(bus, "claude", bus.register_session("claude"))
    assert [m["body"] for m in other.poll(tid, after_message_id=last - 1)["messages"]] == ["for the human"]
    assert read(other, tid) == []


def test_the_cursor_never_passes_unread_follower_mail(env, no_spawn, monkeypatch):
    """A plain inbox can read newer mail of the agent's own while older follower-only mail is
    unread: the cursor it is given (a timeout's) stops before that, so a replay from it, say
    after a reconnect, still delivers it."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1, review_only=True)["thread"]["id"]
    run_job(bus, tid)
    claude = Service(bus, "claude", bus.register_session("claude"))
    read(claude, tid)
    notice = bus.post(tid, SYSTEM, "for the human", kind="status", recipient=HUMAN)["id"]
    bus.post(tid, HUMAN, "to claude", recipient="claude")
    assert [m["body"] for m in claude.inbox()["messages"]] == ["to claude"]
    cursor = claude.wait_timeout(tid, deliver=False)["cursor"]
    assert cursor == notice - 1
    assert [m["body"] for m in claude.poll(tid, after_message_id=cursor)["messages"]] == ["for the human", "to claude"]
    assert read(claude, tid) == []
