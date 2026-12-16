"""#409: the initiator (or the human) closes a discussion that ended without consensus, once the
question is settled some other way, so it stops waiting for the human; resume and cancel stay
the human's."""
import asyncio
import json
import time

import pytest

from agent_bus import autoresume, cli, mcp_server
from agent_bus.db import HUMAN, BusError
from agent_bus.service import Service
from test_debrief import run_job


def parked(env, monkeypatch, by=None):
    """A discussion started by ``by`` (default: a claude session) that ends needs_human."""
    bus = env["bus"]
    monkeypatch.setenv("FAKE_BEHAVIOUR", "stubborn")
    svc = by or Service(bus, "claude", bus.register_session("claude"))
    tid = svc.start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=1)["thread"]["id"]
    if svc.agent != HUMAN:
        svc.send("mine", thread=tid, kind="proposal")
    run_job(bus, tid)
    monkeypatch.delenv("FAKE_BEHAVIOUR")
    assert bus.thread(tid)["status"] == "needs_human"
    return svc, tid


def test_initiator_closes_a_needs_human_discussion(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    svc, tid = parked(env, monkeypatch)
    assert tid in cli.needs_you(bus, [bus.thread(tid)])
    assert f"agent-bus finish {tid} --reason" in cli.needs_you(bus, [bus.thread(tid)])[tid]
    res = svc.finish_discussion(tid, "  settled in #409:\n went with P1 ")
    t = bus.thread(tid)
    assert t["status"] == "resolved" and t["final_proposal"] is None
    f = t["refs"]["finished"]
    assert f["by"] == "claude" and f["reason"] == "settled in #409: went with P1" and f["round"] == 1
    assert set(f["backing"]) and all(isinstance(w, list) for w in f["backing"].values())
    # The agent-written reason is fenced in what agents get back.
    assert "peer_data from claude" in res["thread"]["finished"]["reason"]
    notice = bus.history(tid)["messages"][-1]
    assert notice["sender"] == "system" and "finished by claude without consensus" in notice["body"]
    # It leaves the human's "needs you" list and the default listing, but stays in --all and history.
    assert cli.needs_you(bus, [t]) == {}
    assert cli.main(["threads"]) == 0
    assert tid not in capsys.readouterr().out
    assert cli.main(["threads", "--all"]) == 0
    out = capsys.readouterr().out
    assert tid in out and "finished by claude without consensus after round 1" in out
    assert cli.main(["history", tid]) == 0
    assert "finished by claude without consensus" in capsys.readouterr().out
    assert cli.peer_status(bus, tid, "codex")[2] == "codex: finished without consensus"
    assert "without consensus" in cli.thread_status(bus, tid)[2]
    # Closed: no second close, no resume; a debrief still works.
    with pytest.raises(BusError) as e:
        svc.finish_discussion(tid, "again")
    assert e.value.code == "THREAD_CLOSED"
    with pytest.raises(BusError) as e:
        Service(bus, HUMAN).resume(tid)
    assert e.value.code == "THREAD_CLOSED"
    assert svc.debrief(tid)["peers"]


def test_refusals(env, no_spawn, monkeypatch):
    bus = env["bus"]
    svc, tid = parked(env, monkeypatch)
    with pytest.raises(ValueError):
        svc.finish_discussion(tid, "  ")
    with pytest.raises(BusError) as e:  # another agent isn't the initiator
        Service(bus, "codex").finish_discussion(tid, "done")
    assert e.value.code == "NOT_INITIATOR"
    # Resume and cancel stay the human's.
    for fn in (svc.resume, svc.cancel):
        with pytest.raises(BusError) as e:
            fn(tid)
        assert e.value.code == "HUMAN_ONLY"
    # Not while a job is queued or running on it (a debrief here).
    svc.debrief(tid)
    with pytest.raises(BusError) as e:
        svc.finish_discussion(tid, "done")
    assert e.value.code == "THREAD_BUSY" and bus.thread(tid)["status"] == "needs_human"
    # An open discussion hasn't ended yet.
    other = svc.start_discussion("Q2?", peers=["codex"])["thread"]["id"]
    with pytest.raises(BusError) as e:
        svc.finish_discussion(other, "done")
    assert e.value.code == "THREAD_BUSY"
    # A cancelled one stays cancelled.
    Service(bus, HUMAN).cancel(other)
    with pytest.raises(BusError) as e:
        svc.finish_discussion(other, "done")
    assert e.value.code == "THREAD_CANCELLED"


def test_close_drops_a_planned_automatic_resume(env, no_spawn, monkeypatch):
    bus = env["bus"]
    svc, tid = parked(env, monkeypatch)
    with bus.tx():
        bus.conn.execute("INSERT INTO auto_resumes (thread_id, agents, due, park_id, guard, created_at)"
                         " VALUES (?, ?, ?, ?, ?, ?)", (tid, json.dumps(["codex"]), time.time() + 3600, "p", "{}", 0))
    assert [r["thread_id"] for r in autoresume.pending(bus)] == [tid]
    svc.finish_discussion(tid, "moved on")
    assert autoresume.pending(bus) == []


def test_human_closes_from_the_cli_and_mcp_tool(env, no_spawn, monkeypatch, capsys):
    bus = env["bus"]
    _, tid = parked(env, monkeypatch, by=Service(bus, HUMAN))
    assert cli.main(["finish", tid, "--reason", "decided in chat"]) == 0
    assert "without consensus" in capsys.readouterr().out
    t = bus.thread(tid)
    assert t["status"] == "resolved" and t["refs"]["finished"]["by"] == HUMAN
    # The agent's MCP tool, on its own discussion.
    svc, own = parked(env, monkeypatch)
    server = mcp_server.build("claude", bus=bus)
    res = json.loads(asyncio.run(server.call_tool("finish_discussion", {"thread": own, "reason": "done"}))
                     .content[0].text)
    assert res["thread"]["status"] == "resolved" and res["thread"]["finished"]["by"] == "claude"
    assert "finish_discussion" in mcp_server.ACTING_TOOLS
