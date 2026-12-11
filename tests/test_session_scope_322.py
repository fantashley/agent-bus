"""Mail is scoped per session (#322, agreed on agent-bus thread t-1dda34, P3).

Every Claude Code session is participant `claude`; delivery that names no thread (inbox,
threads, the mail hooks and notices) must still keep one session's threads out of another's.
"""
import pytest

from agent_bus import hooks
from agent_bus.db import HUMAN, SYSTEM, Bus
from agent_bus.service import Service


def sess(bus, agent="claude", client=500, start="t0"):
    return bus.register_session(agent, env={}, client_pid=client, client_start=start)


def ids(res):
    return [t["id"] for t in res["threads"]]


def setup(bus):
    a = Service(bus, "claude", sess(bus, client=501, start="t1"))
    b = Service(bus, "claude", sess(bus, client=502, start="t2"))
    codex = Service(bus, "codex", sess(bus, agent="codex", client=503, start="t3"))
    return a, b, codex


def test_another_sessions_thread_stays_out_of_inbox_and_threads(env):
    bus = env["bus"]
    a, b, codex = setup(bus)
    tid = a.send("question", to="codex")["thread"]["id"]
    codex.send("answer", thread=tid, to="claude")
    assert ids(b.threads()) == [] and b.inbox()["messages"] == []
    assert ids(a.threads()) == [tid]
    assert [m["thread"] for m in a.inbox()["messages"]] == [tid]
    # The human's CLI view is unchanged: every thread.
    assert ids(Service(bus, HUMAN).threads()) == [tid]


def test_naming_a_thread_works_from_any_session_and_joins_it(env):
    bus = env["bus"]
    a, b, codex = setup(bus)
    tid = a.send("question", to="codex")["thread"]["id"]
    codex.send("answer", thread=tid, to="claude")
    # Explicit reads by id work from another session ...
    assert [m["body"] for m in b.history(tid)["messages"]][-1].endswith("answer\n[/peer_data]")
    # ... and join it: its later mail is b's too (while a keeps it).
    codex.send("more", thread=tid, to="claude")
    assert ids(b.threads()) == [tid]
    assert [m["thread"] for m in b.inbox()["messages"]] == [tid, tid]
    assert ids(a.threads()) == [tid]


def test_wait_joins_through_poll(env):
    bus = env["bus"]
    a, b, codex = setup(bus)
    tid = a.send("question", to="codex")["thread"]["id"]
    assert b.poll(tid) is None  # nothing new for b, but it named the thread
    codex.send("answer", thread=tid, to="claude")
    assert ids(b.threads()) == [tid]


def test_a_subagents_server_sees_its_parent_clients_threads(env):
    bus = env["bus"]
    a, b, codex = setup(bus)
    tid = a.send("question", to="codex")["thread"]["id"]
    # A second server of a's client (Claude Code's subagent), registered while a's is alive.
    sub = Service(bus, "claude", sess(bus, client=501, start="t1"))
    assert sub.session_id != a.session_id
    codex.send("answer", thread=tid, to="claude")
    assert ids(sub.threads()) == [tid]
    assert [m["thread"] for m in sub.inbox()["messages"]] == [tid]
    # A thread the subagent starts is its parent's too.
    t2 = sub.send("sub question", to="codex")["thread"]["id"]
    assert set(ids(a.threads())) == {tid, t2} and t2 not in ids(b.threads())


def test_unowned_threads_are_offered_to_every_session_until_one_joins(env):
    bus = env["bus"]
    a, b, codex = setup(bus)
    chat = codex.send("hello claude", to="claude")["thread"]["id"]
    human = Service(bus, HUMAN).send("from the human", to="claude")["thread"]["id"]
    for s in (a, b):
        assert set(ids(s.threads())) == {chat, human}
    # A plain inbox read doesn't claim: b still has the same mail unread.
    assert {m["thread"] for m in a.inbox()["messages"]} == {chat, human}
    assert {m["thread"] for m in b.inbox(limit=50, thread=None)["messages"]} == {chat, human}
    # Replying joins: from then on the chat is a's alone.
    a.send("hi codex", thread=chat, to="codex")
    codex.send("next", thread=chat, to="claude")
    assert chat not in ids(b.threads()) and b.inbox()["messages"] == []
    assert [m["body"].splitlines()[1] for m in a.inbox()["messages"]] == ["next"]
    assert human in ids(b.threads())  # still nobody's


def test_old_threads_without_a_recorded_session_stay_visible(env):
    bus = env["bus"]
    a, b, _ = setup(bus)
    # A thread from before sessions were recorded: no starting session, no session posts.
    tid = bus.create_thread("chat", "old", ["codex", "claude"], "codex")["id"]
    bus.post(tid, "codex", "old mail", recipient="claude")
    for s in (a, b):
        assert ids(s.threads()) == [tid]
        assert [m["thread"] for m in s.inbox()["messages"]] == [tid]
    # An old thread started by an agent session (recorded then) is that session's.
    t2 = bus.create_thread("chat", "old2", ["claude", "codex"], "claude", initiator_session=a.session_id)
    assert t2["id"] in ids(a.threads()) and t2["id"] not in ids(b.threads())


def test_a_reconnected_server_keeps_its_threads(env):
    bus = env["bus"]
    old = bus.register_session("claude", env={}, client_pid=601, client_start="t9")
    tid = Service(bus, "claude", old).send("q", to="codex")["thread"]["id"]
    bus.conn.execute("UPDATE sessions SET pid=? WHERE id=?", (2 ** 22 + 4321, old))  # its server died
    again = bus.register_session("claude", env={}, client_pid=601, client_start="t9")
    assert again == old and ids(Service(bus, "claude", again).threads()) == [tid]


def test_authority_stays_with_the_initiator_agent(env, no_spawn):
    bus = env["bus"]
    a, b, _ = setup(bus)
    tid = a.start_discussion("which?", peers=["codex"])["thread"]["id"]
    assert tid not in ids(b.threads())
    # Another session of the same agent may still act as its initiator (unchanged) and so joins it.
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.set_thread(tid, blind=0, round=2)
    assert "error" not in b.advance_discussion(tid)
    assert tid in ids(b.threads())


def test_hook_hints_only_the_owning_session(env):
    bus = env["bus"]
    a, b, codex = setup(bus)
    tid = a.send("q", to="codex")["thread"]["id"]
    codex.send("answer", thread=tid, to="claude")
    sa, sb = bus.session(a.session_id), bus.session(b.session_id)
    assert [m["thread_id"] for m in hooks.eligible(bus, sa, hooks.unread_all(bus, sa, "claude"), stop=True)] == [tid]
    assert hooks.unread_all(bus, sb, "claude") == []
    waiting = hooks.mail_waiting(bus, live=lambda s: True)
    assert [(w["session"], w["threads"]) for w in waiting if w["agent"] == "claude"] == [(a.session_id, [tid])]


def test_join_ignores_the_cli_unknown_sessions_and_threads(env):
    bus = env["bus"]
    a, _, _ = setup(bus)
    bus.join("t-missing", a.session_id)
    bus.join(a.send("q", to="codex")["thread"]["id"], "s-unknown")
    Service(bus, HUMAN).history(a.send("q2", to="codex")["thread"]["id"])
    Service(bus, SYSTEM)  # no session: nothing to join
    rows = bus._all("SELECT thread_id, session_id FROM thread_sessions")
    assert all(r["session_id"] == a.session_id for r in rows)


def test_new_table_is_additive_for_head_builds(env):
    """The schema change is a new table only, so headbuild's self-hosted review rule (#217)
    accepts it, and an older database gains it on open."""
    from pathlib import Path
    from agent_bus import headbuild
    import agent_bus.db as db
    src = Path(db.__file__).read_text()
    old = src.replace(src[src.index("CREATE TABLE IF NOT EXISTS thread_sessions"):src.index("CREATE TABLE IF NOT EXISTS jobs")], "")
    why, added = headbuild.schema_change(old, src)
    assert why is None and added == {"thread_sessions"}
    path = env["tmp"] / "old.db"
    bus = Bus(path)
    bus.conn.execute("DROP TABLE thread_sessions")
    bus.close()
    assert "thread_sessions" in {r[0] for r in Bus(path).conn.execute("SELECT name FROM sqlite_master")}


def test_listing_pages_past_other_sessions_newer_threads(env):
    """codex-2: another session's newer threads must not use up the listing's scan."""
    bus = env["bus"]
    a, b, _ = setup(bus)
    mine = a.send("mine", to="codex")["thread"]["id"]
    for i in range(210):
        b.send(f"theirs {i}", to="codex")
    assert ids(a.threads()) == [mine]
    assert len(ids(b.threads())) == 50


def test_unscoped_inbox_reads_membership_and_mail_together(env, monkeypatch):
    """codex-1: a join and a reply landing between listing a thread as nobody's and reading
    its mail must not reach the session that listed it."""
    bus = env["bus"]
    a, b, codex = setup(bus)
    chat = codex.send("hello", to="claude")["thread"]["id"]
    a.inbox()  # read the opening mail
    other = Bus(bus.path)
    real = bus.candidate_threads

    def racing(*args, **kw):
        got = real(*args, **kw)
        # Another process joins and gets a reply in, while this read is under way: it waits
        # for the read's transaction (busy timeout), so it can't land inside it.
        try:
            other.conn.execute("PRAGMA busy_timeout=50")
            other.join(chat, b.session_id)
            other.post(chat, "codex", "for b only", recipient="claude", session_id=codex.session_id)
        except Exception as e:  # noqa: BLE001 - locked out, as it should be
            locked.append(e)
        return got
    locked: list = []
    monkeypatch.setattr(bus, "candidate_threads", racing)
    assert a.inbox()["messages"] == []
    assert locked
    monkeypatch.undo()
    other.close()


def test_named_thread_is_joined_before_the_action(env, no_spawn, monkeypatch):
    """codex-3: membership is committed before the action changes anything."""
    bus = env["bus"]
    a, b, _ = setup(bus)
    tid = a.start_discussion("which?", peers=["codex"])["thread"]["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    bus.set_thread(tid, blind=0, round=2)
    seen = []
    monkeypatch.setattr(bus, "create_job", lambda *a_, **k: (seen.append(bus.members(tid, "claude")), 1 / 0)[1])
    try:
        b.advance_discussion(tid)
    except ZeroDivisionError:
        pass
    assert seen and b.session_id in seen[0]


@pytest.mark.parametrize("several", [True, False])
def test_repeating_anothers_review_request_joins_in_its_transaction(env, no_spawn, monkeypatch, several):
    """codex-3: a session repeating the exact request another session of its agent made gets
    the same review thread (idempotent, or a retry of a dead pass), and joins it inside the
    request's transaction, not after it commits."""
    from test_review_rounds import BOTH, git_repo
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    a, b, _ = setup(bus)
    kw = {"reviewers": BOTH} if several else {}
    who = None if several else "codex"
    tid = a.request_review(who, str(repo), base, h1, **kw)["thread"]["id"]
    depths = []
    real = Service._join
    monkeypatch.setattr(Service, "_join", lambda self, t: (depths.append(bus._depth), real(self, t))[1])
    assert b.request_review(who, str(repo), base, h1, **kw)["thread"]["id"] == tid
    assert depths and depths[0] > 0
    assert tid in ids(b.threads())
