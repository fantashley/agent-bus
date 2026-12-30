"""Reviewer-tool papercuts (#477)."""
import asyncio
import json

from agent_bus import broker, livecheck, mcp_server, prompts
from agent_bus import config as cfg
from agent_bus.db import HUMAN
from agent_bus.service import Service

from test_papercuts_393 import calls, flat, run_job


def call(server, tool, args):
    return asyncio.run(server.call_tool(tool, args))


def test_run_in_copy_returns_its_output_as_plain_text(env, monkeypatch):
    server = mcp_server.commands_server(cfg.Config.load())
    monkeypatch.setattr(broker, "load_spec", lambda: None)
    result = broker.Result(exit_code=1, timed_out=False, output='one "quoted"\ntwo\n', omitted=0)
    monkeypatch.setattr(broker, "run", lambda *a: result)
    got = call(server, "run_in_copy", {"command": "x"})
    (block,) = got.content
    assert block.text == 'Command exited with code 1.\n\none "quoted"\ntwo\n'
    assert not getattr(got, "structured_content", None)  # nothing for a client to show in its place
    # The live check reads it back.
    assert livecheck._tool_result(json.dumps({"output": block.text})) == {
        "exit_code": 1, "timed_out": False, "output": result.output}


def test_run_in_copys_refusal_keeps_its_code(env, monkeypatch):
    def refuse():
        raise broker.SpecError("no grant")
    monkeypatch.setattr(broker, "load_spec", refuse)
    (block,) = call(mcp_server.commands_server(cfg.Config.load()), "run_in_copy", {"command": "x"}).content
    assert json.loads(block.text) == {"error": "COMMANDS_UNAVAILABLE", "message": "no grant"}
    assert livecheck._tool_result(json.dumps({"output": block.text}))["error"] == "COMMANDS_UNAVAILABLE"


def test_agys_reading_rules_agree():
    guide, tip = flat(prompts.AGY_HEADLESS), flat(prompts.DISCUSSION_READS)
    assert "make every call you already know you need together in one step" in guide
    assert "make each slice wide enough for the whole function" in guide
    assert "give each function you need a read of its own" in tip and "one at a time" not in tip


def test_open_page_says_it_runs_no_javascript():
    (tool,) = asyncio.run(mcp_server.pages_server().list_tools())
    assert "It runs no JavaScript" in flat(tool.description)


def test_later_rounds_say_the_initiator_may_be_voting(env, no_spawn):
    bus = env["bus"]
    note = "claude doesn't wait for a turn, so it may be voting or revising now."
    me = Service(bus, "claude", bus.register_session("claude", env={}))
    tid = me.start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    me.send("my view", thread=tid, kind="proposal")
    run_job(bus, tid)
    seen = [flat(c["prompt"]) for c in calls(env)]
    later = [p for p in seen if "This is round 2" in p]
    assert later and all(note in p for p in later)
    assert not any(note in p for p in seen if "This is round 1" in p)
    # The human user takes no part in the vote.
    before = len(seen)
    tid = Service(bus, HUMAN).start_discussion("Q?", peers=["codex", "antigravity"], max_rounds=2)["thread"]["id"]
    run_job(bus, tid)
    assert not any("may be voting" in c["prompt"] for c in calls(env)[before:])
