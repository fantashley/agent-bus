"""`agent-bus threads` shows when each thread started and last had activity, and where it was
started, so the human can tie threads to their sessions; a review's follow-ups read in words."""
import json
import os
import time

from agent_bus import cli
from agent_bus.db import HUMAN
from agent_bus.service import Service


def _at(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M"))


def test_threads_table_shows_started_and_active_times_and_where(env, no_spawn, capsys):
    bus = env["bus"]
    home = os.path.expanduser("~")
    claude = Service(bus, "claude", bus.register_session("claude", cwd=f"{home}/src/proj", env={}))
    tid = claude.send("a goal", to="codex")["thread"]["id"]
    bus.conn.execute("UPDATE threads SET created_at=?, updated_at=? WHERE id=?",
                     (_at("2026-12-15 09:05"), _at("2026-12-16 14:30"), tid))
    human = bus.create_thread("discussion", "the human's", ["claude", "codex"], HUMAN, repo="/srv/repo")
    bus.conn.execute("UPDATE threads SET created_at=?, updated_at=? WHERE id=?",
                     (_at("2026-12-14 08:00"), _at("2026-12-14 08:01"), human["id"]))
    assert cli.main(["threads"]) == 0
    lines = capsys.readouterr().out.splitlines()
    head = lines[0]
    row = next(ln for ln in lines if ln.startswith(tid))
    assert row[head.index("STARTED"):].startswith("12-15 09:05  12-16 14:30  ")
    assert row[head.index("ACTIVE"):].startswith("12-16 14:30")
    assert lines[lines.index(row) + 2].strip() == "started by claude in ~/src/proj"
    hrow = next(ln for ln in lines if ln.startswith(human["id"]))
    assert lines.index(hrow) > lines.index(row)  # most recent activity first, as before
    assert lines[lines.index(hrow) + 2].strip() == "started by you in /srv/repo"

    assert cli.main(["threads", "--json"]) == 0
    out = {t["id"]: t for t in json.loads(capsys.readouterr().out)}
    assert out[tid]["created_at"] == "2026-12-15T09:05:00" and out[tid]["updated_at"] == "2026-12-16T14:30:00"
    assert out[tid]["started_in"] == f"{home}/src/proj" and out[human["id"]]["started_in"] == "/srv/repo"

    # The agents' `threads` tool carries them too.
    t = Service(bus, HUMAN).threads()["threads"]
    assert {x["id"]: x["created_at"] for x in t}[tid] == "2026-12-15T09:05:00"


def test_a_thread_with_no_known_place_says_only_who(env, no_spawn, capsys):
    bus = env["bus"]
    t = bus.create_thread("chat", "hi", ["claude", "codex"], "claude")
    assert cli.main(["threads"]) == 0
    lines = capsys.readouterr().out.splitlines()
    row = next(ln for ln in lines if ln.startswith(t["id"]))
    assert lines[lines.index(row) + 2].strip() == "started by claude"
    assert cli.main(["threads", "--json"]) == 0
    assert "started_in" not in json.loads(capsys.readouterr().out)[0]


def test_review_followups_read_in_words(env, no_spawn, capsys):
    bus = env["bus"]
    t = bus.create_thread("review", "r", ["claude", "codex"], "claude")
    bus.set_thread(t["id"], round=3, refs=json.dumps({"follow_ups": 2, "new_blocker_follow_ups": [1, 2],
                                                      "followup_budget": 2}))
    old = bus.create_thread("review", "old", ["claude", "codex"], "claude")
    bus.set_thread(old["id"], round=2, refs=json.dumps({"follow_ups": 1}))
    fresh = bus.create_thread("review", "fresh", ["claude", "codex"], "claude")
    bus.set_thread(fresh["id"], round=1)
    assert cli.main(["threads"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    row = next(ln for ln in lines if ln.startswith(t["id"]))
    assert row[lines[0].index("ROUND"):].startswith("pass 3 ")
    assert (lines[lines.index(row) + 3].strip()
            == "2 follow-ups, 2 with new blocking findings (budget 2); budget warning: reviewers now defer nice-to-haves")
    orow = next(ln for ln in lines if ln.startswith(old["id"]))
    assert lines[lines.index(orow) + 3].strip() == "1 follow-up (budget 3)"  # from before #140
    frow = next(ln for ln in lines if ln.startswith(fresh["id"]))
    nxt = lines[lines.index(frow) + 3] if lines.index(frow) + 3 < len(lines) else ""
    assert "follow-up" not in nxt  # nothing to say before the first follow-up
    assert ",fu" not in out and "nb" not in out
