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
def claude_gated(env, no_spawn, monkeypatch, tmp_path):
    """The gate on for claude (and codex), with a personal claude.ai sign-in in the scratch HOME,
    no managed settings and no other way of signing in.  The tests run each job in-process
    (run_job), so no detached worker may race them for it (#352)."""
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


def install(e, pid="p@m", version="1.0", sha="abc", files=None, record=None, scope="user"):
    """An installed, enabled plugin ``pid`` in the scratch config directory, its folder holding
    ``files`` ({relative path: text}) and a manifest of ``version``: its folder."""
    plugins = config_dir(e) / "plugins"
    root = plugins / "cache" / pid.replace("@", "-") / version
    for rel, text in {".claude-plugin/plugin.json": json.dumps({"name": pid.split("@")[0], "version": version}),
                      **(files or {})}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    listing = plugins / "installed_plugins.json"
    known = json.loads(listing.read_text()) if listing.exists() else {"plugins": {}}
    known["plugins"][pid] = [{"version": version, "gitCommitSha": sha, "scope": scope, "installPath": str(root),
                              **(record or {})}]
    listing.write_text(json.dumps(known))
    on = json.loads((config_dir(e) / "settings.json").read_text()).get("enabledPlugins", {}) \
        if (config_dir(e) / "settings.json").exists() else {}
    settings(e, enabledPlugins={**on, pid: True})
    return root


def test_an_enabled_plugins_update_is_a_new_fingerprint_when_a_part_that_counts_changes(claude_gated):
    install(claude_gated, files={"agents/a.md": "one"})
    fp = fingerprint(claude_gated)[0]
    assert [p["id"] for p in policy()["plugins"]] == ["p@m"]
    install(claude_gated, version="1.1", sha="def", files={"agents/a.md": "two"})
    assert fingerprint(claude_gated)[0] != fp


def test_codex_evidence_keeps_its_fingerprint(claude_gated):
    """The Claude slice leaves Codex's descriptor, and so its stored evidence, as it was."""
    assert isolation.CHECK_RECIPES["codex"] == isolation.CHECK_RECIPE == "5"
    conf = cfg.Config.load()
    desc = isolation.describe(claude_gated["bus"], adapter("codex", conf), "read-only", "/", "/")[0]
    assert desc["check"] == "5" and not {"claude_auth", "claude_settings", "plugins", isolation.ABOUT} & set(desc)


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
    assert not g["ok"] and "changed since the last passing check" in g["error"]
    assert g["changed"] == ["Claude Code's user settings: permissions"]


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


def test_a_half_written_account_file_is_read_again(claude_gated, monkeypatch):
    """Interactive sessions rewrite .claude.json all the time: one bad read isn't a changed sign-in."""
    ad = adapter("claude", cfg.Config.load())
    basis = policy()["basis"]
    good = (home(claude_gated) / ".claude.json").read_text()
    (home(claude_gated) / ".claude.json").write_text("{half")
    real = doctor.claude_sign_in
    calls = []

    def sign_in(*a):
        calls.append(1)
        if len(calls) == 2:
            (home(claude_gated) / ".claude.json").write_text(good)
        return real(*a)

    monkeypatch.setattr(doctor, "claude_sign_in", sign_in)
    monkeypatch.setattr(doctor.time, "sleep", lambda s: None)
    assert doctor.claude_sign_in_recheck(ad, basis) is None
    (home(claude_gated) / ".claude.json").write_text("{half")
    assert "can't be read" in doctor.claude_sign_in_recheck(ad, basis)


# ------------------------------------------------------------- review of PR #347

def test_a_refused_launch_isnt_probed_at_all(claude_gated, monkeypatch, capsys):
    """codex-1: a launch the policy refuses could start what the check rules out."""
    account(claude_gated, "claude_team")
    called = []
    monkeypatch.setattr(livecheck, "check_profile_claude", lambda *a, **k: called.append(1) or [])
    assert doctor.live(claude_gated["bus"], cfg.Config.load(), "claude", repos=[], real=False) == 1
    out = capsys.readouterr().out
    assert not called and "REFUSED" in out and "personal plan" in out
    assert claude_gated["bus"].isolation_checks("claude") == []


def test_a_profile_refused_mid_check_is_inconclusive(claude_gated, monkeypatch):
    conf = cfg.Config.load()
    prof = livecheck.profiles(claude_gated["bus"], conf, "claude", [])[0]
    account(claude_gated, "claude_team")
    lines = livecheck.check_profile_claude(claude_gated["bus"], conf, "claude", prof, "r", 0, real=False)
    assert lines == [["INCONCLUSIVE", "turn:launch", lines[0][2]]] and "refused" in lines[0][2]


def test_a_withdrawal_outlives_any_check_but_a_later_full_pass(claude_gated):
    """codex-2: a failed, partial or concurrent check can't clear a turn's withdrawal."""
    import time
    bus = claude_gated["bus"]
    fp = pass_isolation(claude_gated, participant="claude")
    row = bus.isolation_check(fp)
    started = time.time()
    bus.withdraw_isolation(fp, "claude", "read-only", row["descriptor"], ["FAIL", isolation.TURN_RECHECK, "x"])
    set_config(claude_gated, participants={"claude": {"isolation_waiver": ["write", "mcp"]}})
    bus.record_isolation_check(fp, "claude", "read-only", "inconclusive", "inconclusive", row["descriptor"],
                               [["SKIP", "turn:real:startup", ""]], time.time())
    assert "withdrawn" in gate(claude_gated)["error"]
    # A pass that began before the withdrawal doesn't clear it either.
    bus.record_isolation_check(fp, "claude", "read-only", "pass", "pass", row["descriptor"], [["OK", "a", ""]],
                               started)
    assert "withdrawn" in gate(claude_gated)["error"]
    bus.record_isolation_check(fp, "claude", "read-only", "pass", "pass", row["descriptor"], [["OK", "a", ""]],
                               time.time())
    assert gate(claude_gated)["ok"]


def test_macos_mdm_profiles_are_refused(claude_gated, monkeypatch, tmp_path):
    """codex-3"""
    mdm = tmp_path / "Managed Preferences"
    monkeypatch.setattr(doctor, "MACOS", True)
    monkeypatch.setattr(doctor, "MDM_DIR", mdm)
    assert policy()["unaccounted"] == []
    (mdm / "ashley").mkdir(parents=True)
    (mdm / "ashley" / doctor.CLAUDE_MDM_DOMAIN).write_text("")
    assert any("MDM" in w for w in policy()["unaccounted"])


@pytest.mark.parametrize("key", ["otelHeadersHelper", "awsCredentialExport", "gcpAuthRefresh", "someNewHelper"])
def test_settings_that_run_commands_are_refused(claude_gated, key):
    """codex-4"""
    settings(claude_gated, **{key: "/bin/true"})
    assert any(key in w and "runs on its own" in w for w in policy()["unaccounted"])


@pytest.mark.parametrize("var", ["CLAUDE_CONFIG_DIR", "HOME"])
def test_a_relative_config_dir_is_refused(claude_gated, monkeypatch, var):
    """codex-6"""
    monkeypatch.setenv(var, "rel/dir")
    pol = policy()
    assert pol["basis"] is None and any("is relative" in w for w in pol["unaccounted"])


def test_plugins_from_elsewhere_or_unresolved_are_refused(claude_gated, monkeypatch):
    """codex-7"""
    monkeypatch.setenv("CLAUDE_CODE_PLUGIN_DIRS", "/tmp/x")
    assert any("CLAUDE_CODE_PLUGIN_DIRS" in w for w in policy()["unaccounted"])
    monkeypatch.delenv("CLAUDE_CODE_PLUGIN_DIRS")
    settings(claude_gated, enabledPlugins={"p@m": True, "q@m": True})
    plugins = config_dir(claude_gated) / "plugins"
    plugins.mkdir()
    (plugins / "installed_plugins.json").write_text(json.dumps({"plugins": {"p@m": [
        {"version": "1", "scope": "user", "installPath": str(plugins)},
        {"version": "2", "scope": "project", "projectPath": "/r"}]}}))
    pol = policy()
    assert any("q@m isn't in its installed plugin list" in w for w in pol["unaccounted"])
    assert [p["scope"] for p in pol["plugins"]] == ["user", "project"]
    # An installation whose folder can't be found can't have its content taken in.
    assert any("p@m's folder can't be found (none recorded)" in w for w in pol["unaccounted"])


def test_organization_type_of_another_type_is_refused_not_raised(claude_gated):
    """codex-9"""
    (home(claude_gated) / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationType": []}}))
    assert policy()["basis"] is None
    account(claude_gated)
    (config_dir(claude_gated) / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"subscriptionType": {"x": 1}}}))
    assert policy()["basis"] is None


def test_commands_launches_fingerprint_the_brokers_sandbox(claude_gated, monkeypatch, tmp_path):
    """codex-8: the bwrap the broker runs, and the broker's own code."""
    from agent_bus import launcher as lookup
    conf = cfg.Config.load()
    bin_ = tmp_path / "bwrap-bin"
    bin_.mkdir()
    bwrap = bin_ / "bwrap"
    bwrap.write_text("#!/bin/sh\n")
    bwrap.chmod(0o755)
    monkeypatch.setattr(lookup, "FIXED", (str(bwrap),))
    desc, problems = isolation.describe(claude_gated["bus"], adapter("claude", conf), "commands", "/", "/")
    launcher = desc["sandbox_launcher"]
    assert launcher == {"bwrap": str(bwrap), "sha256": launcher["sha256"], "broker": launcher["broker"]}
    assert launcher["sha256"] and launcher["broker"]
    assert desc["about"]["bwrap"] == {"source": "system", "path": str(bwrap)}  # shown, not fingerprinted
    fp = isolation.fingerprint(desc)
    bwrap.write_text("#!/bin/sh\n# another build\n")
    desc2 = isolation.describe(claude_gated["bus"], adapter("claude", conf), "commands", "/", "/")[0]
    assert isolation.fingerprint(desc2) != fp
    # None in its fixed place: one on the PATH doesn't count (#378), and the refusal says what to do.
    monkeypatch.setattr(lookup, "FIXED", (str(tmp_path / "none" / "bwrap"),))
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    problems = isolation.describe(claude_gated["bus"], adapter("claude", conf), "commands", "/", "/")[1]
    assert any("no usable bwrap" in p and "set `bwrap_path`" in p and "doctor --live --agent claude" in p
               for p in problems), problems


# ------------------------------------------------------------- codex-5: the prompt held until the startup checks out

def answer(rid, body, ok=True):
    return {"type": "control_response", "response": {"subtype": "success" if ok else "error", "request_id": rid,
                                                     "response": body}}


GOOD_INIT = {"current_permission_mode": "dontAsk",
             "account": {"tokenSource": "claude.ai", "apiKeySource": "none", "apiProvider": "firstParty"}}


@pytest.mark.parametrize("rid, body, why", [
    ("agent-bus-initialize", GOOD_INIT, None),
    ("agent-bus-initialize", {**GOOD_INIT, "current_permission_mode": "default"}, "permission mode default"),
    ("agent-bus-initialize", {**GOOD_INIT, "account": {"apiKeySource": "ANTHROPIC_API_KEY", "apiProvider": "firstParty"}},
     "another sign-in"),
    ("agent-bus-initialize", {**GOOD_INIT, "account": {"apiKeySource": "none", "apiProvider": "bedrock"}},
     "another sign-in"),
    ("agent-bus-mcp-status", {"mcpServers": []}, None),
    ("agent-bus-mcp-status", {"mcpServers": [{"name": "github", "status": "pending"}]}, "github"),
    ("agent-bus-mcp-status", {"mcpServers": "x"}, "no readable MCP server list")])
def test_handshake_answers(env, rid, body, why):
    ad = adapter("claude", cfg.Config.load())
    got = ad.handshake_problem(rid, answer(rid, body)["response"])
    assert (got is None) if why is None else (why in got)


def test_the_prompt_goes_in_only_after_both_answers(claude_gated):
    ad = adapter("claude", cfg.Config.load())
    st = StreamState(handshake=set(ad.HANDSHAKE_IDS))
    ad.parse_line(answer("agent-bus-initialize", GOOD_INIT), st, lambda *a: None)
    assert not st.released.is_set()
    ad.parse_line(answer("agent-bus-mcp-status", {"mcpServers": []}), st, lambda *a: None)
    assert st.released.is_set() and not st.abort
    st = StreamState(handshake=set(ad.HANDSHAKE_IDS))
    ad.parse_line(answer("agent-bus-initialize", {}, ok=False), st, lambda *a: None)
    assert "prompt was never sent" in st.abort and not st.released.is_set()


def test_gated_turns_take_their_prompt_as_stream_json_ungated_ones_dont(env, monkeypatch):
    ad = adapter("claude", cfg.Config.load())
    ad.stream_input = ad.holds_prompt()
    assert "--input-format" not in ad.invocation("p", None, "/", []).argv  # GATED is codex only here
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex", "claude"}))
    ad.stream_input = ad.holds_prompt()
    inv = ad.invocation("p", None, "/", [])
    assert "--input-format" in inv.argv and inv.handshake and inv.handshake_ids == ad.HANDSHAKE_IDS


@pytest.mark.parametrize("handshake, why", [
    ({"mcp_status": {"mcpServers": [{"name": "claude.ai Gmail", "status": "pending"}]}}, "MCP server(s)"),
    ({"initialize": {"account": {"apiKeySource": "/login managed key", "apiProvider": "firstParty"}}},
     "another sign-in")])
def test_a_turn_whose_startup_answers_are_wrong_never_gets_its_prompt(claude_gated, monkeypatch, handshake, why):
    pass_isolation(claude_gated, participant="claude")
    monkeypatch.setenv("FAKE_CLAUDE_HANDSHAKE", json.dumps(handshake))
    tid = discussion(claude_gated)
    ends, notices, posted = outcome(claude_gated, tid)
    assert not posted and notices and why in notices[0] and "prompt was never sent" in notices[0]
    log = os.environ["FAKE_LOG"]
    assert not any(json.loads(ln)["agent"] == "claude" for ln in open(log)) if os.path.exists(log) else True
    assert "withdrawn" in gate(claude_gated)["error"]


@pytest.mark.parametrize("source", [[], {"x": 1}, 3])
def test_a_malformed_first_answer_never_lets_a_good_second_one_release_the_prompt(claude_gated, source):
    """codex-10"""
    ad = adapter("claude", cfg.Config.load())
    st = StreamState(handshake=set(ad.HANDSHAKE_IDS))
    bad = {**GOOD_INIT, "account": {"apiProvider": "firstParty", "apiKeySource": source}}
    ad.parse_line(answer("agent-bus-initialize", bad), st, lambda *a: None)
    ad.parse_line(answer("agent-bus-mcp-status", {"mcpServers": []}), st, lambda *a: None)
    assert st.abort and "never sent" in st.abort and not st.released.is_set()


def test_an_unjudgeable_answer_is_refused(claude_gated, monkeypatch):
    ad = adapter("claude", cfg.Config.load())
    monkeypatch.setattr(type(ad), "handshake_problem", lambda *a: 1 / 0)
    st = StreamState(handshake=set(ad.HANDSHAKE_IDS))
    ad.parse_line(answer("agent-bus-initialize", GOOD_INIT), st, lambda *a: None)
    assert "can't read (ZeroDivisionError)" in st.abort


def test_the_brokers_bwrap_is_never_one_on_the_path(claude_gated, monkeypatch, tmp_path, system_bwrap):
    """#378 (was codex-8's anchored PATH lookup): whatever the worker's PATH holds, relative
    entries included, the broker's bwrap is the one agent-bus picks, anchored launch or not."""
    conf = cfg.Config.load()
    checkout, fallback = tmp_path / "checkout", tmp_path / "fallback"
    for d in (checkout / "bin", fallback):
        d.mkdir(parents=True)
        (d / "bwrap").write_text(f"#!/bin/sh\n# {d}\n")
        (d / "bwrap").chmod(0o755)
    ad = adapter("claude", conf)
    seen = set()
    for path in (f"bin{os.pathsep}{fallback}", str(fallback), os.environ["PATH"]):
        monkeypatch.setenv("PATH", path)
        for launch_dir in (str(checkout), None):
            ad.launch_dir = launch_dir
            desc, problems = isolation.describe(claude_gated["bus"], ad, "commands", str(checkout), str(checkout))
            assert desc["sandbox_launcher"]["bwrap"] == system_bwrap and not any("bwrap" in p for p in problems)
            seen.add(isolation.fingerprint(desc))
    assert len(seen) == 1


def test_doctor_says_when_a_withdrawal_outlived_its_check(claude_gated, monkeypatch, capsys):
    """codex-11"""
    bus = claude_gated["bus"]

    def check(bus_, conf, participant, prof, run, index, real=True):
        bus.withdraw_isolation(prof["fingerprint"], participant, prof["mode"], prof["descriptor"],
                               ["FAIL", isolation.TURN_RECHECK, "its sign-in changed"])
        return [["OK", "turn:fresh", ""], ["OK", "write:x", ""], ["OK", "mcp:x", ""]]

    monkeypatch.setattr(livecheck, "check_profile_claude", check)
    assert doctor.live(bus, cfg.Config.load(), "claude", repos=[], real=False) == 1
    out = capsys.readouterr().out
    assert "a turn withdrew its evidence while this check ran (its sign-in changed)" in out
    assert "withdrawn" in gate(claude_gated)["error"]


def test_doctors_profiles_describe_the_launch_a_worker_makes(claude_gated, monkeypatch, tmp_path, system_bwrap):
    """codex-8: `doctor --live`'s profile descriptor names the bwrap the worker's turn will run."""
    checkout, fallback = tmp_path / "co", tmp_path / "fb"
    for d in (checkout / "bin", fallback):
        d.mkdir(parents=True)
        (d / "bwrap").write_text(f"#!/bin/sh\n# {d}\n")
        (d / "bwrap").chmod(0o755)
    monkeypatch.setenv("PATH", f"bin{os.pathsep}{fallback}")
    prof = {"mode": "commands", "repo": str(checkout), "launch_dir": str(checkout), "cwd": str(checkout),
            "path": None, "web_search": True, "dirs": None}
    desc, problems = livecheck.describe_profile(claude_gated["bus"], cfg.Config.load(), "claude", prof)
    assert desc["sandbox_launcher"]["bwrap"] == system_bwrap
    assert not any("bwrap" in p for p in problems)


def test_the_service_preflight_describes_the_anchored_commands_launch(claude_gated, monkeypatch, tmp_path):
    """codex-8: a review's preflight gate describes its commands turn from the checkout, as the worker launches it."""
    from test_claude_commands_17 import offline
    from test_peer_commands import opt_in
    opt_in(claude_gated)
    offline(claude_gated)
    monkeypatch.setattr(peers.ClaudeAdapter, "commands_unavailable", lambda self: None)
    repo = claude_gated["repo"]
    (repo / "bin").mkdir(exist_ok=True)
    (repo / "bin" / "bwrap").write_text("#!/bin/sh\n")
    (repo / "bin" / "bwrap").chmod(0o755)
    monkeypatch.setenv("PATH", f"bin{os.pathsep}{os.environ['PATH']}")
    bus = claude_gated["bus"]
    svc = Service(bus, "codex", bus.register_session("codex"))
    why = svc._isolation_refusal("claude", str(repo), None, "review")
    assert why and "relative entries" not in why and "doctor --live --agent claude" in why
