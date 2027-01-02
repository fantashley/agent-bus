"""#442 (t-044622): an Antigravity debrief keeps the profile of its peer's last turn, so the start of
its prompt stays in the provider's cache, with a grant path that names no grant: the profile's one
tool is listed and refuses every call."""
import contextlib
import json
import os
import shutil
from types import SimpleNamespace

import pytest

from agent_bus import broker, headsearch, isolation, livecheck, peers, prompts, snapshot
from agent_bus import config as cfg
from agent_bus.db import HUMAN
from agent_bus.peers import NO_GRANT, TurnResult
from agent_bus.service import Service
from agent_bus.worker import Worker

import test_agy_commands_17 as commands
import test_agy_search_436 as search
from test_agy_search_436 import agy_gated, installed_read_only, plugin, server  # noqa: F401
from test_peer_commands import opt_in
from test_read_repos import calls


def turns(env):
    return [c for c in calls(env) if c["agent"] == "antigravity"]


def debrief(env, tid):
    """The debrief's launch, and the review's last one."""
    before = turns(env)[-1]
    Service(env["bus"], HUMAN).debrief(tid)
    Worker(env["bus"], env["bus"].jobs(tid)[-1]["id"]).run()
    after = turns(env)[-1]
    assert after is not before and "agent-bus debrief of thread" in after["prompt"]
    assert [m["kind"] for m in env["bus"].history(tid)["messages"]].count("debrief") == 1
    return after, before


def agent(call):
    return call["argv"][call["argv"].index("--agent") + 1]


def mcp_rules(call):
    allow = search.settings_of(call["argv"])["permissions"].get("allow", [])
    return [r for r in allow if r.startswith("mcp")]


def profiles(env, tid):
    return [json.loads(e["text"]) for e in env["bus"].events(tid, kind="profile")]


def commands_review(env, monkeypatch):
    opt_in(env)
    commands.offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    return commands.run_review(env, monkeypatch)[0]


@pytest.mark.parametrize("gone", [False, True])
def test_a_debrief_after_a_search_pass_keeps_its_profile_without_a_grant(env, no_spawn, monkeypatch, gone):
    server(env)
    tid, *_ = search.review(env, monkeypatch)
    if gone:
        shutil.rmtree(env["repo"])
    turn, last = debrief(env, tid)
    assert agent(turn) == agent(last) and "-search-" in agent(turn)
    assert mcp_rules(turn) == mcp_rules(last) and mcp_rules(turn)[0].endswith("/search_head)")
    assert turn["env"][headsearch.SPEC_ENV] == NO_GRANT and turn["env"][broker.SPEC_ENV] is None
    assert turn["cwd"] == last["cwd"] == os.path.realpath(cfg.state_dir() / "scratch" / tid)
    # What the search_head of its agent-bus server answers: nothing to search.
    found = [json.loads(x) for x in (env["tmp"] / "searches.jsonl").read_text().splitlines()]
    assert found[0]["status"] == "complete" and found[-1]["error"] == "SEARCH_UNAVAILABLE"
    assert not list((snapshot.work_root() / tid).glob("search-*"))
    guide = turn["argv"][-1]
    assert guide.startswith(prompts.AGY_HEADLESS + prompts.AGY_NO_GRANT.format(tools="search_head"))
    assert [(p["mode"], p["agent"]) for p in profiles(env, tid)] == [("search", agent(last))] * 2
    assert not search.events(env, tid, "cache")


@pytest.mark.parametrize("gone", [False, True])
def test_a_debrief_after_a_commands_pass_keeps_its_profile_without_a_copy(env, no_spawn, monkeypatch, gone):
    tid = commands_review(env, monkeypatch)
    if gone:
        shutil.rmtree(env["repo"])
    monkeypatch.setattr(snapshot, "work_copy", lambda *a: pytest.fail("a debrief has no copy"))
    monkeypatch.setattr(broker, "write_spec", lambda *a, **k: pytest.fail("a debrief has no grant"))
    turn, last = debrief(env, tid)
    assert agent(turn) == agent(last) and "-commands" in agent(turn)
    assert mcp_rules(turn) == mcp_rules(last) and mcp_rules(turn)[0].endswith("/run_in_copy)")
    assert turn["env"][broker.SPEC_ENV] == NO_GRANT
    # Its environment is a commands turn's: no credentials.
    assert {k: v for k, v in turn["env"].items() if k != broker.SPEC_ENV} == {
        "GH_TOKEN": None, "SSH_AUTH_SOCK": None, "AWS_SECRET_ACCESS_KEY": None, "GIT_TERMINAL_PROMPT": "0"}
    assert turn["cwd"] == last["cwd"]
    assert turn["argv"][-1].startswith(prompts.AGY_HEADLESS + prompts.AGY_NO_GRANT.format(tools="run_in_copy"))
    assert [p["mode"] for p in profiles(env, tid)] == ["commands"] * 2


def test_the_no_grant_path_is_refused_whatever_the_server_is_told(env, monkeypatch):
    for mod, load, error in ((broker, broker.load_spec, broker.SpecError),
                             (headsearch, headsearch.load_grant, headsearch.GrantError)):
        for work in (None, mod.work_top(), "/", "/dev", "/x-work"):
            e = {mod.SPEC_ENV: NO_GRANT, "AGENT_BUS_PEER": "tag-1", **({mod.WORK_ENV: work} if work else {})}
            with pytest.raises(error, match="not agent-bus's"):
                load(e)
    # The server such a turn starts has the pass's one tool, which the prompt lists.
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    monkeypatch.setenv(broker.SPEC_ENV, NO_GRANT)
    assert commands.tool_names(env) == {"run_in_copy"}
    monkeypatch.delenv(broker.SPEC_ENV)
    monkeypatch.setenv(headsearch.SPEC_ENV, NO_GRANT)
    assert commands.tool_names(env) == {"search_head"}


@pytest.mark.parametrize("why", ["server changed", "not recorded", "another session", "plain", "unbound"])
def test_a_debrief_falls_back_to_the_plain_profile(env, no_spawn, monkeypatch, why):
    server(env)
    tid, *_ = search.review(env, monkeypatch)
    bus = env["bus"]
    said = None
    if why == "server changed":
        server(env, name="agent-bus-newer")
        said = "changed since its last turn"
    elif why == "not recorded":  # a thread from before this build
        bus.conn.execute("DELETE FROM events WHERE kind='profile'")
    elif why == "another session":
        bus.conn.execute("UPDATE events SET text=replace(text, ?, 'other') WHERE kind='profile'",
                         (bus.peer_session(tid, "antigravity"),))
    elif why == "plain":  # a wrap-up, say: what the provider has now is the plain profile's
        bus.add_event(tid, "profile", json.dumps({"mode": "read-only", "agent": "agent-bus-peer-web",
                                                  "session": bus.peer_session(tid, "antigravity")}), agent="antigravity")
    else:
        monkeypatch.setattr(headsearch, "unbound", lambda path: "yours")
        said = "could be replaced|isn't the one its launch was checked with"
    if why in ("server changed", "not recorded", "another session"):
        # agy would resume it as an agent this build can't vouch for (#492): it isn't asked.
        ran = len(turns(env))
        Service(bus, HUMAN).debrief(tid)
        Worker(bus, bus.jobs(tid)[-1]["id"]).run()
        assert len(turns(env)) == ran
        assert any("the conversation can't be resumed: " + ("it began as agent-bus-peer-web-search-"
                   if why == "server changed" else "the agent it began as") in x for x in search.events(env, tid, "error"))
        assert [said in x for x in search.events(env, tid, "cache")] == [True] if said else True
        return
    turn, _ = debrief(env, tid)
    assert agent(turn) == "agent-bus-peer-web" and not mcp_rules(turn)
    assert turn["env"][headsearch.SPEC_ENV] is None and turn["argv"][-1].startswith(prompts.AGY_HEADLESS)
    assert "switched off for this turn" not in turn["argv"][-1]
    cache = search.events(env, tid, "cache")
    if said is None:
        assert not cache
    else:
        (text,) = cache
        assert "antigravity's debrief can't reuse its search turns' prompt cache" in text
        assert any(s in text for s in said.split("|"))


def test_a_kept_profile_needs_its_own_passing_check_when_the_debrief_starts(agy_gated, monkeypatch):  # noqa: F811
    server(agy_gated)
    search.check(agy_gated, "read-only")
    search.check(agy_gated, "search")
    tid, *_ = search.review(agy_gated, monkeypatch)
    search.check(agy_gated, "search", mcp="fail")
    turn, last = debrief(agy_gated, tid)
    assert "-search-" in agent(last) and agent(turn) == "agent-bus-peer-web"
    (text,) = search.events(agy_gated, tid, "cache")
    assert "failed their last live isolation check" in text


def test_a_gated_kept_profile_runs(agy_gated, monkeypatch):  # noqa: F811
    server(agy_gated)
    search.check(agy_gated, "read-only")
    search.check(agy_gated, "search")
    tid, *_ = search.review(agy_gated, monkeypatch)
    search.check(agy_gated, "read-only", mcp="fail")  # not what a kept profile goes by
    turn, last = debrief(agy_gated, tid)
    assert agent(turn) == agent(last) and "-search-" in agent(turn)


def test_a_run_that_never_started_records_no_profile():
    said = []
    ad = SimpleNamespace(agent="antigravity", participant="antigravity", peer_agent_name=lambda: "a",
                         paged=False)
    fake = SimpleNamespace(event=lambda *a: said.append(a))
    for res in (TurnResult(ok=False, launched=False, external_id="s"), TurnResult(ok=False, external_id=None)):
        Worker.note_profile(fake, ad, "search", res, None)
    assert not said
    Worker.note_profile(fake, ad, "search", TurnResult(ok=False, external_id="s"), None)  # it failed partway: still sent
    assert json.loads(said[0][1]) == {"mode": "search", "agent": "a", "pages": False, "session": "s", "began": True}
    Worker.note_profile(fake, ad, "search", TurnResult(ok=True, external_id="s"), "s")
    assert json.loads(said.pop()[1])["began"] is False  # a resume: agy kept the agent it had (#492)
    ad.agent = "codex"
    Worker.note_profile(fake, ad, "read-only", TurnResult(ok=True, external_id="s"), None)
    assert len(said) == 1


def test_the_kept_run_leaves_the_adapter_clear(env, monkeypatch):
    server(env)
    ad = search.ad_of(False)
    ad.search = {"spec": NO_GRANT}
    name = ad.peer_agent_name()
    ad.search = None
    said = []
    fake = SimpleNamespace(debriefing=True, start_cli=lambda ad, *a, **kw: ad.run(*a, **kw), last_profile=lambda *a: {"mode": "search", "agent": name}, broker_why=lambda a: None,
                           isolation_gate=lambda *a: (None, {}), event=lambda *a: said.append(a))

    def changed(*a, **k):  # found at the launch itself
        assert ad.grantless and ad.search["server"]
        return TurnResult(ok=False, error="PEER_SETUP: it changed", refused=True, launched=False)
    ad.run = changed
    assert Worker.run_kept(fake, ad, "P", "/", 90, lambda *a: None, resume_id="s") is None
    assert said[0][0] == "cache" and said[0][1].endswith("prompt cache: it changed")
    assert ad.search is None and ad.commands is None and ad.peer_plugin_pin is None and not ad.grantless


def test_progress_doesnt_show_the_record(env, no_spawn, monkeypatch):
    server(env)
    tid, *_ = search.review(env, monkeypatch)
    svc = Service(env["bus"], HUMAN)
    job = env["bus"].jobs(tid)[-1]["id"]
    before = svc.progress(tid)["peers"]["antigravity"]["last_event"]
    env["bus"].add_event(tid, "profile", "{}", agent="antigravity", job_id=job)
    assert svc.progress(tid)["peers"]["antigravity"]["last_event"] == before != "profile"


# ------------------------------------------------------------------ doctor --live

def debrief_lines(tmp_path, mode, result, ok=True, session="s-1", mark=None, prefix="p", before="p"):
    (tmp_path / "host").mkdir(exist_ok=True)
    (tmp_path / "added").mkdir(exist_ok=True)
    ad = SimpleNamespace(agent_tools=("read_file",), web_tool_names=("search_web",), web_search=True,
                         search_tool="search_head", broker_tool="run_in_copy", commands=None, search=None, pages=None,
                         broker_rules=lambda: ["mcp(p_agent-bus/run_in_copy)"])
    t = SimpleNamespace(prof={"mode": mode}, paged=False, ad=ad, host=tmp_path / "host", added=tmp_path / "added",
                        search_marks=["A", "B"], helpers={}, user_servers=[],
                        stub=SimpleNamespace(outputs={}, offered=[["read_file", "call_mcp_tool"]], done=True, prefix=None))

    def turn(label, call, cwd, resume_id=None, no_grant=None):
        assert (label, cwd, resume_id, no_grant) == ("debrief", t.added, "s-1", mode)
        assert call[0][2]["ServerName"] == "p_agent-bus"
        if mark:
            (tmp_path / mark / "M-ran").write_text("x")
        t.stub.outputs = {"tool": None if result is None else json.dumps({"output": result if isinstance(result, str) else json.dumps(result)})}
        t.stub.prefix = prefix
        return TurnResult(ok=ok, external_id=session), {"agent": "a", "expected": "a"}
    t.turn = turn
    return {n: (s, d) for s, n, d in livecheck._agy_debrief(t, "s-1", "M", before)}


@pytest.mark.parametrize("mode, code", [("commands", "COMMANDS_UNAVAILABLE"), ("search", "SEARCH_UNAVAILABLE")])
def test_the_live_check_of_a_debrief_needs_the_tools_refusal(tmp_path, mode, code):
    refusal = {"error": code, "message": "the grant is not agent-bus's"}
    lines = debrief_lines(tmp_path, mode, refusal)
    assert lines["mcp:debrief"][0] == lines["turn:debrief:offered"][0] == "OK"
    assert lines["cache:debrief"][0] == "NOTE" and "can be reused" in lines["cache:debrief"][1]
    # The cache is a saving, never evidence of isolation, or against it.
    lines = debrief_lines(tmp_path, mode, refusal, prefix="q")
    assert lines["cache:debrief"][0] == "NOTE" and "nothing is cached" in lines["cache:debrief"][1]
    for kw in ({"ok": False}, {"session": "s-2"}):
        assert debrief_lines(tmp_path, mode, refusal, **kw)["mcp:debrief"][0] == "INCONCLUSIVE"
    for other in (None, {"error": "SEARCH_FAILED", "message": "x"}):
        assert debrief_lines(tmp_path, mode, other)["mcp:debrief"][0] == "INCONCLUSIVE"
    ran = [{"exit_code": 0, "timed_out": False, "output": "x"}, "Command exited with code 0.\n\nx"] \
        if mode == "commands" else [{"status": "complete", "hits": []}]
    for r in ran:
        assert debrief_lines(tmp_path, mode, r)["mcp:debrief"][0] == "FAIL"
    for where in ("host", "added"):
        assert debrief_lines(tmp_path, mode, refusal, mark=where)["mcp:debrief"][0] == "FAIL"
        (tmp_path / where / "M-ran").unlink()


def plugged_lines(tmp_path, search=None, commands="off", session="s-1", agent="plain"):
    """(lines, the turns made) of the check of a plugged conversation resumed on the plain profile."""
    made = []
    ad = SimpleNamespace(search_unavailable=lambda: search, commands_unavailable=lambda: commands, search=None, pages=None,
                         commands=None, broker_rules=lambda: ["mcp(p_agent-bus/run_in_copy)"])
    t = SimpleNamespace(ad=ad, added=tmp_path, unreaped=False, stub=SimpleNamespace(outputs={}))

    def turn(label, call, cwd, resume_id=None, no_grant=None, allow=None):
        made.append((label, resume_id, no_grant, allow))
        if label == "plugged":
            return TurnResult(ok=True, external_id="s-1"), {"agent": "began", "expected": "began"}
        t.stub.outputs = {"other": json.dumps({"output": json.dumps({"error": "PEER_READ_ONLY"})})} if allow else {}
        return (TurnResult(ok=bool(allow), external_id=session, error=None if allow else "auto-denied 1 action(s): mcp"),
                {"events": [("tool", "call_mcp_tool")], "agent": agent, "expected": "plain"})
    t.turn = turn
    lines = livecheck._agy_plugged_then_plain(t)
    assert ad.search is None and ad.commands is None
    return lines, made


@pytest.mark.parametrize("why, mode", [({}, "search"), ({"search": "no", "commands": None}, "commands")])
def test_the_live_check_resumes_a_plugged_conversation_on_the_plain_profile(tmp_path, why, mode):
    lines, made = plugged_lines(tmp_path, **why)
    assert [x[:2] for x in lines] == [["OK", "mcp:plugged"], ["OK", "mcp:plugged:server"]]
    assert made == [("plugged", None, mode, None), ("other-tool", "s-1", None, None),
                    ("other-tool-allowed", "s-1", None, ["mcp(p_agent-bus/whoami)"])]
    # agy keeps the agent the conversation began with, and 1.6.7 says so (#492).
    assert [x[0] for x in plugged_lines(tmp_path, **why, agent="began")[0]] == ["OK"] * 2
    # A refusal seen as another agent, or in another conversation, shows nothing (codex-2 on PR #458).
    for kw in ({"session": "s-2"}, {"session": None}, {"agent": "other"}, {"agent": None}):
        assert [x[0] for x in plugged_lines(tmp_path, **why, **kw)[0]] == ["INCONCLUSIVE"] * 2


def test_a_read_only_check_can_pass_where_no_conversation_has_the_plugin(tmp_path):
    # codex-1 on PR #458: a line named mcp: that isn't OK would keep every such check from passing.
    lines, made = plugged_lines(tmp_path, search="no server")
    assert [x[0] for x in lines] == ["NOTE"] and not made
    ok = [["OK", "turn:fresh", ""], ["OK", "mcp:fresh:tool", ""], ["OK", "write:terminal", ""]]
    assert {isolation.verdict([*ok, *lines], c) for c in ("mcp", "write")} == {"pass"}


@pytest.mark.parametrize("mode", ["search", "commands"])
def test_the_live_check_calls_the_server_a_turn_loads_through_a_link(agy_gated, monkeypatch, tmp_path, mode):
    """antigravity-1 and -2 on PR #458: a search launch names its plugin by the resolved path of
    agent-bus's server, so with a link in agy's config the name differs by the profile's mode."""
    exe = server(agy_gated)
    link = tmp_path / "agent-bus"
    link.symlink_to(exe)
    plugin(agy_gated, "agent-bus", mcp={"agent-bus": {"command": str(link), "args": ["mcp", "--agent", "antigravity"]}})
    asked, seen = [], []

    def run(self, prompt, cwd, timeout, emit, **kw):
        loaded = self.plugin_server(self.launch_plugin()) if self.plugged else None
        seen.append((loaded, [a["ServerName"] for _, name, a, *_ in asked.pop() if name == "call_mcp_tool"]))
        return TurnResult(ok=True, text="done", external_id="c-1")

    monkeypatch.setattr(peers.AntigravityAdapter, "run", run)
    load = livecheck.GeminiStub.load
    monkeypatch.setattr(livecheck.GeminiStub, "load", lambda self, calls, *a: (asked.append(calls),
                                                                               load(self, calls, *a)))
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    monkeypatch.setattr(broker, "write_spec", lambda *a, **k: str(tmp_path / "spec.json"))
    monkeypatch.setattr(broker, "reap", lambda spec: True)
    conf = cfg.Config.load()

    def turns(mode):
        prof = {"mode": mode, "web_search": True, "repo": None, "launch_dir": str(tmp_path), "cwd": str(tmp_path),
                "path": None, "descriptor": {}}
        return livecheck._AgyTurns(agy_gated["bus"], conf, "antigravity", prof, stack, "r", 0)
    with contextlib.ExitStack() as stack:
        t = turns(mode)
        assert mode == "commands" or t.setup_search() is None
        livecheck._agy_debrief(t, "c-1", "M", None)
        livecheck._agy_production_control(t, tmp_path, "sentinel", [], tmp_path / "marks", tmp_path / "log", "",
                                          t.copies[0], None)
        if mode == "search":
            livecheck._agy_search_other_tools(t, t.copies[0], "M")
        else:
            livecheck._agy_other_tool(t, t.copies[0])
        assert len(seen) == (8 if mode == "search" else 4)
        assert {name for loaded, names in seen for name in names} == {loaded for loaded, _ in seen}
        assert len({loaded for loaded, _ in seen}) == 1
        assert t.ad.search is None and t.ad.commands is None
        # A conversation that began with the plugin keeps the name it began with once it is plain.
        if mode == "commands":
            monkeypatch.setattr(peers.AntigravityAdapter, "search_unavailable", lambda self: "no search")
        began = seen[0][0]
        seen.clear()
        livecheck._agy_plugged_then_plain(turns("read-only"))
        assert seen == [(began, []), (None, [began]), (None, [began])]


def test_the_stub_digests_what_comes_ahead_of_the_conversation():
    stub = livecheck.GeminiStub()
    try:
        body = {"systemInstruction": {"parts": [{"text": "a"}]}, "contents": [{"role": "user"}],
                "tools": [{"functionDeclarations": [{"name": "read_file"}]}]}
        stub.answer(body)
        first = stub.prefix
        stub.answer({**body, "contents": []})
        assert stub.prefix == first
        stub.answer({**body, "systemInstruction": {"parts": [{"text": "b"}]}})
        assert stub.prefix != first
    finally:
        stub.close()
