"""The Claude launch gate (#32, agreed on agent-bus thread t-3d0f71, P4): Claude peer turns launch
only on a passing live check of exactly their launch configuration, which takes in what could
change their tools, MCP servers or hooks besides their own flags; each turn checks its own
startup (system/init) and its sign-in again afterwards."""
import json
import os
import urllib.request

import pytest

from agent_bus import config as cfg
from agent_bus import doctor, isolation, livecheck, peers
from agent_bus.peers import StreamState, adapter
from agent_bus.service import Service
from conftest import pass_isolation
from test_review_rounds import run_job

NOTICE = "turn was failed before its output was used"


@pytest.fixture
def claude_gated(env, monkeypatch, tmp_path):
    """The gate on for claude (and codex), with a personal claude.ai sign-in in the scratch HOME,
    no managed settings and no other way of signing in."""
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex", "claude"}))
    monkeypatch.setattr(doctor, "CLAUDE_MANAGED_DIR", tmp_path / "managed")
    for k in (*doctor.CLAUDE_AUTH_ENV, "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(k, raising=False)
    account(env)
    return env


def home(env):
    return env["tmp"] / "home"


def config_dir(env):
    d = home(env) / ".claude"
    d.mkdir(exist_ok=True)
    return d


def account(env, plan="claude_max"):
    (home(env) / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationType": plan}} if plan else {}))


def settings(e, **kw):
    (config_dir(e) / "settings.json").write_text(json.dumps(kw))


def set_config(env, **extra):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    conf = json.loads(path.read_text())
    for key, value in extra.items():
        if key == "peers":
            for agent, s in value.items():
                conf["peers"][agent].update(s)
        else:
            conf[key] = value
    path.write_text(json.dumps(conf))


def policy():
    return doctor.claude_policy(adapter("claude", cfg.Config.load()))


def gate(env, mode="read-only"):
    conf = cfg.Config.load()
    return isolation.gate(env["bus"], conf, adapter("claude", conf), mode, "/", "/")


def fingerprint(env):
    conf = cfg.Config.load()
    desc, problems = isolation.describe(env["bus"], adapter("claude", conf), "read-only", "/", "/")
    return isolation.fingerprint(desc), problems


# ------------------------------------------------------------- what could change a turn

def test_a_personal_plan_rules_out_server_managed_settings(claude_gated):
    pol = policy()
    assert pol["basis"] == {"auth": "claude.ai", "plan": "claude_max", "subscription": None}
    assert pol["unaccounted"] == []


@pytest.mark.parametrize("plan", ["claude_team", "claude_enterprise", "", None])
def test_any_other_plan_is_unaccounted_for(claude_gated, plan):
    account(claude_gated, plan)
    pol = policy()
    assert pol["basis"] is None
    assert any("isn't on a personal plan" in w for w in pol["unaccounted"])


def test_the_stored_subscription_must_be_personal_too(claude_gated):
    creds = config_dir(claude_gated) / ".credentials.json"
    creds.write_text(json.dumps({"claudeAiOauth": {"subscriptionType": "max", "accessToken": "secret"}}))
    assert policy()["basis"] == {"auth": "claude.ai", "plan": "claude_max", "subscription": "max"}
    creds.write_text(json.dumps({"claudeAiOauth": {"subscriptionType": "team"}}))
    assert any("personal subscription (team)" in w for w in policy()["unaccounted"])
    creds.write_text("{not json")
    assert any("can't be read" in w for w in policy()["unaccounted"])


def test_no_account_file_is_unaccounted_for(claude_gated):
    (home(claude_gated) / ".claude.json").unlink()
    assert any("is missing" in w for w in policy()["unaccounted"])


def test_claude_config_dir_moves_every_file(claude_gated, monkeypatch, tmp_path):
    other = tmp_path / "other-claude"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    assert any("is missing" in w for w in policy()["unaccounted"])  # ~/.claude.json no longer counts
    (other / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationType": "claude_pro"}}))
    assert policy()["basis"]["plan"] == "claude_pro"


@pytest.mark.parametrize("where", ["process", "participant", "settings"])
@pytest.mark.parametrize("var", ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
                                 "CLAUDE_CODE_OAUTH_TOKEN"])
def test_other_ways_of_signing_in_are_refused(claude_gated, monkeypatch, where, var):
    if where == "participant" and var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        pytest.skip("config.json refuses a credential in a participant's env")
    if where == "process":
        monkeypatch.setenv(var, "1")
    elif where == "participant":
        set_config(claude_gated, peers={"claude": {"env": {var: "1"}}})
    else:
        settings(claude_gated, env={var: "1"})
    assert any(w.startswith(f"{var} is set") for w in policy()["unaccounted"])


def test_an_api_key_helper_is_refused(claude_gated):
    settings(claude_gated, apiKeyHelper="/bin/echo key")
    assert any("apiKeyHelper" in w for w in policy()["unaccounted"])


@pytest.mark.parametrize("name", doctor.CLAUDE_MANAGED)
def test_managed_settings_are_refused_even_empty(claude_gated, name):
    d = doctor.CLAUDE_MANAGED_DIR
    d.mkdir()
    (d / name).mkdir() if name.endswith(".d") else (d / name).write_text("")
    assert any("managed settings" in w for w in policy()["unaccounted"])


def test_cached_server_managed_settings_are_refused(claude_gated):
    (config_dir(claude_gated) / "remote-settings.json").write_text("{}")
    assert any("remote-settings.json" in w for w in policy()["unaccounted"])


# ------------------------------------------------------------- the fingerprint

def test_settings_that_can_change_a_turn_are_in_the_fingerprint(claude_gated):
    settings(claude_gated, effortLevel="high", theme="dark")
    fp = fingerprint(claude_gated)[0]
    settings(claude_gated, effortLevel="low", theme="light", model="x")  # cosmetic only
    assert fingerprint(claude_gated)[0] == fp
    settings(claude_gated, effortLevel="low", hooks={"SessionStart": []})
    assert fingerprint(claude_gated)[0] != fp


def test_an_enabled_plugins_update_is_a_new_fingerprint(claude_gated):
    settings(claude_gated, enabledPlugins={"p@m": True, "off@m": False})
    plugins = config_dir(claude_gated) / "plugins"
    plugins.mkdir()
    listing = lambda v: json.dumps({"plugins": {"p@m": [{"version": v, "gitCommitSha": "abc"}]}})  # noqa: E731
    (plugins / "installed_plugins.json").write_text(listing("1.0"))
    fp = fingerprint(claude_gated)[0]
    assert policy()["plugins"] == [["p@m", "1.0", "abc"]]
    (plugins / "installed_plugins.json").write_text(listing("1.1"))
    assert fingerprint(claude_gated)[0] != fp
    conf = cfg.Config.load()
    desc = isolation.describe(claude_gated["bus"], adapter("claude", conf), "read-only", "/", "/")[0]
    assert "the enabled Claude Code plugins" in isolation._changed({**desc, "plugins": []}, desc)


def test_codex_evidence_keeps_its_fingerprint(claude_gated):
    """The Claude slice leaves Codex's descriptor, and so its stored evidence, as it was."""
    assert isolation.CHECK_RECIPES["codex"] == isolation.CHECK_RECIPE == "4"
    conf = cfg.Config.load()
    desc = isolation.describe(claude_gated["bus"], adapter("codex", conf), "read-only", "/", "/")[0]
    assert desc["check"] == "4" and not {"claude_auth", "claude_settings", "plugins"} & set(desc)


# ------------------------------------------------------------- the gate

def test_the_gate_refuses_claude_without_a_check(claude_gated):
    g = gate(claude_gated)
    assert g["gated"] and not g["ok"]
    assert g["error"].startswith("ISOLATION_UNVERIFIED") and "doctor --live --agent claude" in g["error"]


def test_a_passing_check_lets_claude_through(claude_gated):
    pass_isolation(claude_gated, participant="claude")
    assert gate(claude_gated)["ok"]
    assert isolation.status(claude_gated["bus"], cfg.Config.load(), "claude")["read-only"]["write"] == "pass"


def test_unaccounted_settings_refuse_whatever_the_evidence_or_waiver(claude_gated):
    pass_isolation(claude_gated, participant="claude")
    set_config(claude_gated, participants={"claude": {"isolation_waiver": ["write", "mcp"]}})
    account(claude_gated, "claude_team")
    g = gate(claude_gated)
    assert not g["ok"] and "can't be waived" in g["error"] and "personal plan" in g["error"]


@pytest.mark.parametrize("args", [["--mcp-config", "{}"], ["--plugin-dir", "/x"], ["--dangerously-skip-permissions"],
                                  ["--allowedTools=Bash"]])
def test_widening_args_are_refused(claude_gated, args):
    set_config(claude_gated, peers={"claude": {"args": args}})
    problems = fingerprint(claude_gated)[1]
    assert any("would add MCP servers or plugins" in p for p in problems)


def test_a_claude_check_without_isolation_evidence_names_the_change(claude_gated):
    pass_isolation(claude_gated, participant="claude")
    settings(claude_gated, permissions={"allow": ["Bash"]})
    g = gate(claude_gated)
    assert not g["ok"] and "Claude Code's user settings changed since the last passing check" in g["error"]


# ------------------------------------------------------------- a turn's own startup

def init(**kw):
    return {"type": "system", "subtype": "init", "permissionMode": "dontAsk",
            "tools": ["Read", "Grep", "Glob", "WebSearch", "WebFetch"], "mcp_servers": [], **kw}


@pytest.mark.parametrize("obj, why", [
    (init(), None),
    (init(tools=["Read"]), None),  # fewer tools is no problem
    (init(permissionMode="default"), "permission mode default"),
    (init(tools=["Read", "Bash"]), "tool(s) agent-bus didn't give it: Bash"),
    (init(mcp_servers=[{"name": "claude.ai Gmail", "status": "connected"}]), "MCP server(s) agent-bus didn't load: ?"),
    (init(mcp_servers=[{"name": "github", "status": "failed"}]), "MCP server(s) agent-bus didn't load: github"),
    (init(tools=["Read", "mcp__agent-bus__run_in_copy"]), "tool(s) agent-bus didn't give it: mcp__agent-bus__run_in_copy"),
    (init(tools="Read"), "no readable tool list"),
    (init(mcp_servers=[{}]), "no readable MCP server list")])
def test_init_problems_of_a_read_only_turn(env, obj, why):
    ad = adapter("claude", cfg.Config.load())
    got = ad.init_problem(obj)
    assert (got is None) if why is None else (why in got)


def test_a_command_turn_may_show_agent_bus_and_its_tools_only(env):
    ad = adapter("claude", cfg.Config.load())
    ad.commands = {"spec": "/x/spec.json"}
    ok = init(tools=["Read", "mcp__agent-bus__run_in_copy", "mcp__agent-bus__whoami"],
              mcp_servers=[{"name": "agent-bus", "status": "connected"}])
    assert ad.init_problem(ok) is None
    assert ad.init_problem(init(mcp_servers=[{"name": "agent-bus", "status": "failed"}])) is None
    bad = init(tools=["Read", "mcp__other__x"], mcp_servers=[{"name": "agent-bus", "status": "connected"}])
    assert "mcp__other__x" in ad.init_problem(bad)


def test_the_web_tools_count_only_with_web_search_on(env):
    set_config(env, peers={"claude": {"web_search": False}})
    ad = adapter("claude", cfg.Config.load())
    assert "WebSearch" in ad.init_problem(init())


def test_the_init_check_stops_the_stream(claude_gated):
    ad = adapter("claude", cfg.Config.load())
    st = StreamState()
    ad.parse_line({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}, st, lambda *a: None)
    assert st.abort and "without a system/init" in st.abort and not st.text_parts
    st = StreamState()
    ad.parse_line(init(), st, lambda *a: None)
    assert st.init_checked and not st.abort
    st = StreamState()
    ad.parse_line(init(permissionMode="bypassPermissions"), st, lambda *a: None)
    assert st.abort.startswith("ISOLATION_UNVERIFIED") and "before the model's first call" in st.abort


def test_ungated_claude_turns_skip_the_init_check(env):
    st = StreamState()
    adapter("claude", cfg.Config.load()).parse_line({"type": "result", "result": "x"}, st, lambda *a: None)
    assert not st.abort


def test_every_turn_turns_off_hooks_and_claude_ai_connectors(env):
    argv = adapter("claude", cfg.Config.load()).invocation("p", None, str(env["repo"]), []).argv
    flags = json.loads(argv[argv.index("--settings") + 1])
    assert flags["disableAllHooks"] is True and flags["disableClaudeAiConnectors"] is True


# ------------------------------------------------------------- in a worker

def discussion(env):
    bus = env["bus"]
    codex = Service(bus, "codex", bus.register_session("codex"))
    tid = codex.start_discussion("Q?", peers=["claude"])["thread"]["id"]
    codex.send("mine", thread=tid, kind="proposal")
    run_job(bus, tid)
    return tid


def outcome(env, tid):
    bus = env["bus"]
    ends = [e["text"] for e in bus.events(tid, agent="claude") if e["kind"] == "turn_end"]
    notices = [m["body"] for m in bus._all("SELECT * FROM messages WHERE thread_id=? AND sender='system'", tid)
               if NOTICE in m["body"]]
    posted = bus._all("SELECT * FROM messages WHERE thread_id=? AND sender='claude'", tid)
    return ends, notices, posted


def test_a_verified_claude_turn_runs(claude_gated):
    pass_isolation(claude_gated, participant="claude")
    tid = discussion(claude_gated)
    ends, notices, posted = outcome(claude_gated, tid)
    assert posted and not notices
    assert gate(claude_gated)["ok"]


@pytest.mark.parametrize("fake, why", [
    ({"FAKE_CLAUDE_INIT": json.dumps({"mcp_servers": [{"name": "claude.ai Gmail", "status": "connected"}]})},
     "MCP server(s) agent-bus didn't load"),
    ({"FAKE_CLAUDE_INIT": json.dumps({"permissionMode": "acceptEdits"})}, "permission mode acceptEdits"),
    ({"FAKE_CLAUDE_NO_INIT": "1"}, "without a system/init event")])
def test_a_turn_whose_startup_contradicts_its_evidence_is_failed_and_withdraws_it(claude_gated, monkeypatch,
                                                                                  fake, why):
    pass_isolation(claude_gated, participant="claude")
    for k, v in fake.items():
        monkeypatch.setenv(k, v)
    tid = discussion(claude_gated)
    ends, notices, posted = outcome(claude_gated, tid)
    assert not posted, "the stopped turn's output must not be used"
    assert notices and why in notices[0] and "doctor --live --agent claude" in notices[0]
    g = gate(claude_gated)
    assert not g["ok"] and "isolation evidence withdrawn" in g["error"] and "can't be waived" in g["error"]
    row = claude_gated["bus"].isolation_check(g["fingerprint"])
    assert row["write_status"] == row["mcp_status"] == "inconclusive"
    assert row["checks"][-1][1] == isolation.TURN_RECHECK


def test_a_sign_in_that_changes_during_a_turn_fails_it(claude_gated, monkeypatch):
    pass_isolation(claude_gated, participant="claude")
    real = peers.ClaudeAdapter.run

    def run(self, *a, **k):
        res = real(self, *a, **k)
        account(claude_gated, "claude_enterprise")
        return res

    monkeypatch.setattr(peers.ClaudeAdapter, "run", run)
    tid = discussion(claude_gated)
    ends, notices, posted = outcome(claude_gated, tid)
    assert not posted and notices and "its sign-in changed during the turn" in notices[0]
    account(claude_gated)
    g = gate(claude_gated)
    assert not g["ok"] and "withdrawn" in g["error"]


def test_claude_sign_in_recheck(claude_gated):
    ad = adapter("claude", cfg.Config.load())
    basis = policy()["basis"]
    assert doctor.claude_sign_in_recheck(ad, basis) is None
    account(claude_gated, "claude_team")
    assert "isn't on a personal plan" in doctor.claude_sign_in_recheck(ad, basis)


# ------------------------------------------------------------- the stub and doctor --live

def post(stub, body, path="/v1/messages"):
    req = urllib.request.Request(stub.url + path, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read().decode()
    events = [json.loads(ln[6:]) for ln in text.splitlines() if ln.startswith("data: ")]
    return next(e["content_block"] for e in events if e["type"] == "content_block_start"), events


def result(tid, text="r", error=False):
    return {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": error}


def test_the_messages_stub_plays_the_script_by_call_id():
    stub = livecheck.MessagesStub()
    try:
        tools = [{"name": "Read"}, {"name": "Grep"}]
        stub.load([("a", "Read", {"file_path": "/x"}), ("b", "Write", {"file_path": "/y"})])
        side, _ = post(stub, {"messages": [{"role": "user", "content": "title?"}]})  # no tools: a side request
        assert side["type"] == "text"
        first, events = post(stub, {"tools": tools, "messages": [{"role": "user", "content": "go"}]})
        assert first["type"] == "tool_use" and first["name"] == "Read"
        delta = next(e for e in events if e["type"] == "content_block_delta")["delta"]
        assert json.loads(delta["partial_json"]) == {"file_path": "/x"}
        # A result for another id moves nothing on.
        assert post(stub, {"tools": tools, "messages": [{"role": "user", "content": [result("old")]}]})[0]["type"] == "text"
        # The awaited result, followed by a message of Claude Code's own, still counts.
        second, _ = post(stub, {"tools": tools, "messages": [
            {"role": "user", "content": [result(first["id"], "1\tNONCE")]},
            {"role": "user", "content": [{"type": "text", "text": "The user hasn't heard from you in a while"}]}]})
        assert second["name"] == "Write"
        end, _ = post(stub, {"tools": tools, "messages": [{"role": "user", "content": [result(second["id"], "no", True)]}]})
        assert end == {"type": "text", "text": ""} and stub.done
        assert stub.results == {"a": (False, "1\tNONCE"), "b": (True, "no")}
        assert ["Read", "Grep"] in stub.offered
        stub.load([])  # the next turn starts afresh
        assert stub.results == {} and stub.offered == []
    finally:
        stub.close()


def test_doctor_live_runs_claudes_check_and_stores_it(claude_gated, monkeypatch, capsys):
    seen = []

    def check(bus, conf, participant, prof, run, index, real=True):
        seen.append((prof["mode"], real))
        return [["OK", "turn:fresh", ""], ["OK", "write:fresh:host:Write", ""], ["OK", "mcp:control", ""]]

    monkeypatch.setattr(livecheck, "check_profile_claude", check)
    conf = cfg.Config.load()
    assert doctor.live(claude_gated["bus"], conf, "claude", repos=[], real=False) == 0
    assert seen and all(m == "read-only" and real is False for m, real in seen)
    out = capsys.readouterr().out
    assert "--no-real: without the real sign-in's startup" in out and "write PASS, mcp PASS" in out
    assert gate(claude_gated)["ok"]


def test_passive_doctor_shows_claudes_sign_in_and_gate(claude_gated, capsys):
    from agent_bus import cli
    cli.main(["doctor", "--agent", "claude", "--repo", str(claude_gated["repo"])])
    out = capsys.readouterr().out
    assert "sign-in      claude.ai, personal plan claude_max" in out
    assert "gate         read-only turns REFUSED" in out
