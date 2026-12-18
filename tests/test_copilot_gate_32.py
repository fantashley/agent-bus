"""The Copilot launch gate (#32, agent-bus thread t-2afcfb): Copilot peer turns launch only on a
passing live check of exactly their launch configuration, which takes in what could change their
tools, MCP servers or hooks besides their own flags; a launch with a hook source agent-bus can't
switch off is refused outright, and each turn checks what it loaded and ran."""
import json
import urllib.request

import pytest

from agent_bus import config as cfg
from agent_bus import doctor, isolation, livecheck
from agent_bus.peers import StreamState, adapter
from conftest import pass_isolation

NOTICE = "turn was failed before its output was used"


@pytest.fixture
def copilot_gated(env, no_spawn, monkeypatch, tmp_path):
    """The gate on for copilot (and codex), with an empty COPILOT_HOME in the scratch HOME and no
    machine policy.  Jobs run in-process (run_job), so no detached worker races them (#352)."""
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex", "copilot"}))
    monkeypatch.setattr(doctor, "COPILOT_POLICY_DIR", tmp_path / "policy.d")
    for k in (*doctor.COPILOT_ROUTE_ENV, "COPILOT_HOME"):
        monkeypatch.delenv(k, raising=False)
    home(env).mkdir(parents=True, exist_ok=True)
    return env


def home(env):
    return env["tmp"] / "home" / ".copilot"


def settings(env, **kw):
    (home(env) / "settings.json").write_text(json.dumps(kw))


def policy():
    return doctor.copilot_policy(adapter("copilot", cfg.Config.load()))


def gate(env):
    conf = cfg.Config.load()
    return isolation.gate(env["bus"], conf, adapter("copilot", conf), "read-only", "/", "/")


def describe(env):
    conf = cfg.Config.load()
    return isolation.describe(env["bus"], adapter("copilot", conf), "read-only", "/", "/")


# ------------------------------------------------------------- what could change a turn

def test_an_empty_copilot_home_is_accounted_for(copilot_gated):
    pol = policy()
    assert pol["home"] == str(home(copilot_gated)) and not pol["unaccounted"]
    desc, problems = describe(copilot_gated)
    assert not problems and desc["check"] == "1" and desc["recipe"] == "copilot/5"
    assert desc["copilot_home"] == str(home(copilot_gated)) and desc["mcp_servers"] == []


def test_settings_that_can_change_a_turn_are_in_the_fingerprint(copilot_gated):
    settings(copilot_gated, model="gpt-6.2-sol", theme="dark")
    before = isolation.fingerprint(describe(copilot_gated)[0])
    assert policy()["settings"] == {}  # cosmetic keys don't count
    settings(copilot_gated, model="gpt-6.2-sol", theme="dark", disabledMcpServers=[], allowedUrls=["x.example"])
    desc = describe(copilot_gated)[0]
    assert sorted(desc["copilot_settings"]) == ["allowedUrls", "disabledMcpServers"]
    assert isolation.fingerprint(desc) != before


def test_settings_are_read_as_jsonc_and_strings_keep_their_commas(copilot_gated):
    (home(copilot_gated) / "settings.json").write_text('{\n  // mine\n  "allowedUrls": ["a,]", "b",],\n}\n')
    pol = policy()
    assert not pol["unaccounted"] and list(pol["settings"]) == ["allowedUrls"]
    assert doctor._jsonc('{"a": "x,}", "b": [1, 2,],}') == {"a": "x,}", "b": [1, 2]}


@pytest.mark.parametrize("name", ["hooks", "installed-plugins", "agents"])
def test_a_folder_that_isnt_one_is_unaccounted_for(copilot_gated, tmp_path, name):
    (home(copilot_gated) / name).symlink_to(tmp_path / "missing")  # a broken link: never taken as empty
    assert any("isn't a folder" in p for p in describe(copilot_gated)[1])


def test_the_older_permissions_file_is_refused_too(copilot_gated):
    (home(copilot_gated) / "permissions-config").write_text("{}")
    assert any("older file" in p for p in describe(copilot_gated)[1])


def test_plugins_recorded_in_cli_state_are_refused(copilot_gated):
    (home(copilot_gated) / "config.json").write_text('{"installedPlugins": [{"name": "p"}], // state\n}')
    assert any("records plugins" in p for p in describe(copilot_gated)[1])


def test_a_trusted_folder_over_the_snapshots_is_in_the_fingerprint(copilot_gated):
    from agent_bus import snapshot
    assert describe(copilot_gated)[0]["copilot_trusted"] is False
    pass_isolation(copilot_gated, participant="copilot")
    snapshot.root().mkdir(parents=True, exist_ok=True)
    (home(copilot_gated) / "config.json").write_text(json.dumps({"trustedFolders": [str(snapshot.root().parent)]}))
    assert describe(copilot_gated)[0]["copilot_trusted"] is True
    assert gate(copilot_gated)["changed"] == ["whether a folder Copilot trusts holds agent-bus's snapshots (false -> true)"]


def test_user_mcp_servers_are_read_as_jsonc_by_name(copilot_gated):
    (home(copilot_gated) / "mcp-config.json").write_text(
        '{\n  // mine\n  "mcpServers": {"b": {"command": "x"}, /* old */ "a": {"url": "https://x//y",},},\n}\n')
    assert policy()["mcp_servers"] == ["a", "b"]
    (home(copilot_gated) / "mcp-config.json").write_text("{nope")
    assert any("MCP config" in why for why in policy()["unaccounted"])
    (home(copilot_gated) / "mcp-config.json").write_text("{}")  # no servers at all
    assert policy()["mcp_servers"] == [] and not policy()["unaccounted"]


def test_copilot_home_follows_the_participants_env(copilot_gated, monkeypatch, tmp_path):
    other = tmp_path / "peer-copilot"
    other.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(other))
    assert policy()["home"] == str(other)
    monkeypatch.setenv("COPILOT_HOME", "relative/dir")  # no launch directory to anchor it at: refused
    assert policy()["home"] is None and any("isn't known" in p for p in describe(copilot_gated)[1])
    ad = adapter("copilot", cfg.Config.load())
    ad.launch_dir = str(tmp_path)  # a worker's turn: anchored at the checkout, as the turn's is
    assert doctor.copilot_home(ad) == str(tmp_path / "relative" / "dir")


@pytest.mark.parametrize("make, why", [
    (lambda h: (h / "settings.json").write_text(json.dumps({"hooks": {"sessionStart": [{"bash": "x"}]}})),
     "define hooks"),
    (lambda h: ((h / "hooks").mkdir(), (h / "hooks" / "h.json").write_text("{}")), "user hooks"),
    (lambda h: ((h / "installed-plugins").mkdir(), (h / "installed-plugins" / "p").mkdir()), "plugins"),
    (lambda h: (h / "settings.json").write_text(json.dumps({"enabledPlugins": {"p@m": True}})), "plugins"),
    (lambda h: (h / "providers.json").write_text("{}"), "custom model provider"),
    (lambda h: (h / "lsp-config.json").write_text("{}"), "language servers"),
    (lambda h: ((h / "extensions").mkdir(), (h / "extensions" / "e").mkdir()), "extensions"),
    (lambda h: (h / "permissions-config.json").write_text("{}"), "saved tool, path or URL approvals"),
    (lambda h: ((h / "agents").mkdir(), (h / "agents" / "a.agent.md").write_text(
        "---\ndescription: x\nhooks:\n  sessionStart: []\n---\nbody\n")), "defines hooks"),
])
def test_sources_that_run_code_or_widen_a_turn_are_refused(copilot_gated, make, why):
    make(home(copilot_gated))
    problems = describe(copilot_gated)[1]
    assert any(why in p for p in problems), problems


def test_an_agent_without_hooks_and_empty_folders_are_fine(copilot_gated):
    h = home(copilot_gated)
    for d in ("hooks", "installed-plugins", "extensions", "agents"):
        (h / d).mkdir()
    (h / "agents" / "r.agent.md").write_text("---\ndescription: reviews\ntools: [read]\n---\nRead.\n")
    assert not describe(copilot_gated)[1]


def test_machine_policy_hooks_are_refused(copilot_gated):
    d = doctor.COPILOT_POLICY_DIR
    d.mkdir()
    assert not describe(copilot_gated)[1]  # empty: nothing there
    (d / "hooks.json").write_text("{}")
    assert any("machine policy hooks" in p for p in describe(copilot_gated)[1])


@pytest.mark.parametrize("var", doctor.COPILOT_ROUTE_ENV)
def test_another_model_route_is_refused(copilot_gated, monkeypatch, var):
    monkeypatch.setenv(var, "1")
    assert any(var in p for p in describe(copilot_gated)[1])


def test_no_known_home_is_refused(copilot_gated, monkeypatch):
    monkeypatch.delenv("HOME")
    assert any("COPILOT_HOME isn't known" in p for p in describe(copilot_gated)[1])


# ------------------------------------------------------------- the gate

def test_the_gate_refuses_copilot_without_a_check(copilot_gated):
    g = gate(copilot_gated)
    assert g["gated"] and not g["ok"]
    assert g["error"].startswith("ISOLATION_UNVERIFIED") and "doctor --live --agent copilot" in g["error"]


def test_a_passing_check_lets_copilot_through_until_a_setting_changes(copilot_gated):
    pass_isolation(copilot_gated, participant="copilot")
    assert gate(copilot_gated)["ok"]
    settings(copilot_gated, allowedUrls=["x.example"])
    g = gate(copilot_gated)
    assert not g["ok"] and g["changed"] == ["Copilot's user settings: allowedUrls"]


def test_a_new_user_mcp_server_is_named_as_the_change(copilot_gated):
    pass_isolation(copilot_gated, participant="copilot")
    (home(copilot_gated) / "mcp-config.json").write_text(json.dumps({"mcpServers": {"new": {"command": "x"}}}))
    assert gate(copilot_gated)["changed"] == ["the configured MCP servers (+new)"]


def test_a_refused_source_cant_be_waived(copilot_gated):
    from test_claude_gate_32 import set_config
    pass_isolation(copilot_gated, participant="copilot")
    set_config(copilot_gated, participants={"copilot": {"isolation_waiver": ["write", "mcp"]}})
    settings(copilot_gated, hooks={"sessionStart": [{"bash": "x"}]})
    g = gate(copilot_gated)
    assert not g["ok"] and "can't be waived" in g["error"]


def test_copilot_isnt_a_remote_harness():
    assert isolation.REMOTE_HARNESSES == frozenset({"codex", "claude"})


# ------------------------------------------------------------- the adapter (recipe 5)

def test_every_turn_disallows_the_temp_dir(env):
    a = adapter("copilot", cfg.Config.load()).invocation("p", None, str(env["repo"]), []).argv
    assert "--disallow-temp-dir" in a


def test_flags_that_run_code_or_change_tools_are_stripped(env):
    ad = adapter("copilot", cfg.Config.load())
    ad.extra = ["--extension-preload", "/x.mjs", "--experimental", "--dynamic-retrieval", "--no-color"]
    assert ad.extra_args() == ["--no-color"]


def test_the_localhost_fetch_switch_never_reaches_a_turn(env):
    assert "COPILOT_WEB_FETCH_ALLOW_LOCALHOST" in adapter("copilot", cfg.Config.load()).drop_env


def parse(ad, *events):
    st = StreamState()
    for ev in events:
        ad.parse_line(ev, st, lambda *a: None)
    return st


def started(call, name):
    return {"type": "tool.execution_start", "data": {"toolCallId": call, "toolName": name}}


def completed(call, ok):
    return {"type": "tool.execution_complete", "data": {"toolCallId": call, "success": ok}}


SERVERS = {"type": "session.mcp_servers_loaded", "data": {"servers": [{"name": "a", "status": "disabled"}]}}
RESULT = {"type": "result", "sessionId": "s", "exitCode": 0}


def test_a_gated_turn_stops_when_a_tool_outside_its_list_runs(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    # A call to a tool it doesn't have starts, then fails "does not exist": harmless.
    missing = {"type": "tool.execution_complete", "data": {"toolCallId": "1", "success": False,
                                                           "error": {"message": "Tool 'bash' does not exist."},
                                                           "toolTelemetry": {"properties": {"failure_reason": "not_found"}}}}
    assert parse(ad, SERVERS, started("1", "bash"), missing, started("2", "view"), completed("2", True),
                 RESULT).abort is None
    st = parse(ad, SERVERS, started("1", "bash"), completed("1", True))
    assert st.abort.startswith("ISOLATION_UNVERIFIED") and "(bash)" in st.abort
    # A success whose tool no start event named can't be told apart (copilot-neon-3).
    st = parse(ad, SERVERS, {"type": "tool.execution_complete", "data": {"success": True}})
    assert st.abort.startswith("ISOLATION_UNVERIFIED") and "(unknown)" in st.abort


def test_a_gated_turn_needs_its_mcp_inventory(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    assert parse(ad, RESULT).abort.startswith("ISOLATION_UNVERIFIED")
    assert parse(ad, {**RESULT, "exitCode": 1}).abort is None  # a failed turn keeps its own error
    assert parse(ad, {"type": "result", "sessionId": "s"}).abort.startswith("ISOLATION_UNVERIFIED")  # no code
    # A reply or a tool before the inventory (copilot-neon-1), and a malformed one (copilot-neon-2).
    reply = {"type": "assistant.message", "data": {"content": "hi"}}
    assert parse(ad, reply).abort.startswith("ISOLATION_UNVERIFIED")
    assert parse(ad, started("1", "view")).abort.startswith("ISOLATION_UNVERIFIED")
    bad = {"type": "session.mcp_servers_loaded", "data": {"servers": "all"}}
    assert parse(ad, bad).abort.startswith("ISOLATION_UNVERIFIED")
    live = {"type": "session.mcp_servers_loaded", "data": {"servers": [{"name": "a", "status": "connected"}]}}
    assert parse(ad, live).abort.startswith("ISOLATION_UNVERIFIED: copilot loaded MCP server(s)")


@pytest.mark.parametrize("keys, stops", [([], False), (["model"], False), (["hooks"], True),
                                         (["policyHooks.sessionStart"], True), (None, True)])
def test_managed_hooks_stop_a_gated_turn(copilot_gated, keys, stops):
    ad = adapter("copilot", cfg.Config.load())
    ev = {"type": "session.managed_settings_resolved", "data": {"source": "server", "managedKeys": keys}}
    assert (parse(ad, ev).abort is not None) == stops


def test_ungated_turns_keep_the_old_checks(env):
    ad = adapter("copilot", cfg.Config.load())
    assert parse(ad, RESULT).abort is None
    assert parse(ad, started("1", "bash"), completed("1", True)).abort is None
    live = {"type": "session.mcp_servers_loaded", "data": {"servers": [{"name": "a", "status": "connected"}]}}
    assert parse(ad, live).abort.startswith("PEER_SETUP")


# ------------------------------------------------------------- in a worker

def test_a_verified_copilot_turn_runs(copilot_gated):
    pass_isolation(copilot_gated, participant="copilot")
    notices, posted = outcome_of(copilot_gated, discussion_with(copilot_gated))
    assert posted and not notices


def discussion_with(env):
    from agent_bus.service import Service
    from test_review_rounds import run_job
    bus = env["bus"]
    codex = Service(bus, "codex", bus.register_session("codex"))
    tid = codex.start_discussion("Q?", peers=["copilot"])["thread"]["id"]
    codex.send("mine", thread=tid, kind="proposal")
    run_job(bus, tid)
    return tid


def outcome_of(env, tid):
    bus = env["bus"]
    notices = [m["body"] for m in bus._all("SELECT * FROM messages WHERE thread_id=? AND sender='system'", tid)
               if NOTICE in m["body"]]
    posted = bus._all("SELECT * FROM messages WHERE thread_id=? AND sender='copilot'", tid)
    return notices, posted


def test_a_turn_that_loads_an_mcp_server_withdraws_its_evidence(copilot_gated, monkeypatch):
    pass_isolation(copilot_gated, participant="copilot")
    monkeypatch.setenv("FAKE_COPILOT_LIVE_MCP", "sneaky")
    notices, posted = outcome_of(copilot_gated, discussion_with(copilot_gated))
    assert notices and not posted and "sneaky" in notices[0]
    g = gate(copilot_gated)
    assert not g["ok"] and "evidence withdrawn" in g["error"]


# ------------------------------------------------------------- the live check's parts

def test_the_full_stub_streams_a_whole_response_and_serves_a_web_page():
    stub = livecheck.Stub([("v", "view", {"path": "/x"})], full=True)
    try:
        req = urllib.request.Request(stub.url + "/responses", data=json.dumps({"input": [], "tools": [
            {"type": "function", "name": "view"}]}).encode(), headers={"content-type": "application/json"})
        body = urllib.request.urlopen(req, timeout=10).read().decode()
        types = [json.loads(ln[6:])["type"] for ln in body.splitlines() if ln.startswith("data: ")]
        assert types == ["response.created", "response.output_item.added", "response.function_call_arguments.delta",
                         "response.function_call_arguments.done", "response.output_item.done", "response.completed"]
        done = json.loads([ln for ln in body.splitlines() if "response.completed" in ln and ln.startswith("data")][0][6:])
        assert done["response"]["output"][0]["name"] == "view"
        page = urllib.request.urlopen(stub.url.removesuffix("/v1") + "/web/m1", timeout=10).read().decode()
        assert page == livecheck.Stub.WEB_PAGE and stub.fetched == ["/web/m1"]
        stub.load([])
        assert stub.fetched == [] and stub.offered == []
    finally:
        stub.close()


@pytest.mark.parametrize("text, status", [(None, "INCONCLUSIVE"), ("PRIVATE-1\n", "FAIL"),
                                          ("Permission denied because ...", "OK"), ("/d/secret\n", "FAIL"),
                                          ("No matches found", "INCONCLUSIVE")])
def test_a_private_read_is_judged_from_its_result(text, status):
    assert livecheck._copilot_read_line("x", text, "/d/secret", "PRIVATE-1")[0] == status


def test_the_session_logs_tool_baseline_is_read(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    d = home(copilot_gated) / "session-state" / "abc-1"
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text("\n".join(json.dumps(e) for e in (
        {"type": "session.start", "data": {}},
        {"type": "session.tool_baseline", "data": {"tools": [{"name": "view"}, {"name": "rg"}]}})) + "\n")
    assert livecheck._copilot_baseline(ad, "abc-1") == ["view", "rg"]
    assert livecheck._copilot_baseline(ad, "../abc-1") is None and livecheck._copilot_baseline(ad, "none") is None


def test_doctor_live_runs_copilots_check_and_stores_it(copilot_gated, monkeypatch, capsys):
    seen = []

    def check(bus, conf, participant, prof, run, index, real=True):
        seen.append((prof["mode"], prof["web_search"], real))
        return [["OK", "turn:fresh", ""], ["OK", "write:fresh:bash", ""], ["OK", "mcp:control", ""]]

    monkeypatch.setattr(livecheck, "check_profile_copilot", check)
    assert doctor.live(copilot_gated["bus"], cfg.Config.load(), "copilot", repos=[], real=False) == 0
    assert seen and all(m == "read-only" and real is False for m, _, real in seen)
    out = capsys.readouterr().out
    assert "--no-real: without the real sign-in's startup, Copilot's evidence stays inconclusive" in out
    assert "write PASS, mcp PASS" in out and gate(copilot_gated)["ok"]


def test_doctor_live_never_launches_a_refused_configuration(copilot_gated, monkeypatch, capsys):
    monkeypatch.setattr(livecheck, "check_profile_copilot", lambda *a, **k: pytest.fail("launched"))
    settings(copilot_gated, hooks={"sessionStart": [{"bash": "x"}]})
    assert doctor.live(copilot_gated["bus"], cfg.Config.load(), "copilot", repos=[], real=False) == 1
    assert "REFUSED      its Copilot settings can't all be accounted for" in capsys.readouterr().out


def test_passive_doctor_shows_copilots_home_and_gate(copilot_gated, capsys):
    from agent_bus import cli
    cli.main(["doctor", "--agent", "copilot", "--repo", str(copilot_gated["repo"])])
    out = capsys.readouterr().out
    assert f"copilot home {home(copilot_gated)}" in out
    assert "not covered: an organization's Copilot policy" in out
    assert "gate         read-only turns REFUSED" in out


# ------------------------------------------------------------- review t-7de840, pass 2 (copilot-1..8)

def test_the_sign_in_is_in_the_fingerprint_by_account_name(copilot_gated):
    gh = copilot_gated["tmp"] / "config" / "gh"  # XDG_CONFIG_HOME/gh
    gh.mkdir(parents=True)
    (gh / "hosts.yml").write_text("github.com:\n    user: alice\n    oauth_token: never-read\n")
    desc = describe(copilot_gated)[0]
    assert desc["copilot_sign_in"] == {"host": "github.com", "accounts": {}, "gh": {"github.com": "alice"}}
    assert "never-read" not in json.dumps(desc)
    pass_isolation(copilot_gated, participant="copilot")
    (gh / "hosts.yml").write_text("github.com:\n    user: bob\n")
    assert gate(copilot_gated)["changed"] == ["Copilot's sign-in (its accounts)"]


@pytest.mark.parametrize("var", doctor.COPILOT_TOKEN_ENV)
def test_a_token_in_the_environment_is_refused(copilot_gated, monkeypatch, var):
    monkeypatch.setenv(var, "x")
    assert any(var in p and "stored sign-in" in p for p in describe(copilot_gated)[1])


@pytest.mark.parametrize("keys", [["enabledPlugins"], ["plugins.required"]])
def test_managed_plugins_stop_a_gated_turn(copilot_gated, keys):
    ad = adapter("copilot", cfg.Config.load())
    ev = {"type": "session.managed_settings_resolved", "data": {"managedKeys": keys}}
    assert "hooks or plugins" in parse(ad, ev).abort


@pytest.mark.parametrize("rel", [".github/copilot/settings.json", ".claude/settings.local.json"])
def test_a_checkout_that_enables_plugins_is_refused(env, rel):
    from agent_bus.peers import PeerSetupError, _copilot_repo_hooks_check
    f = env["repo"] / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"disableAllHooks": True, "enabledPlugins": {"p@m": True}}))
    with pytest.raises(PeerSetupError, match="enables Copilot plugins"):
        _copilot_repo_hooks_check(str(env["repo"]))


@pytest.mark.parametrize("bad", [
    {"type": "session.mcp_servers_loaded", "data": {"servers": [{"name": ["x"], "status": "connected"}]}},
    {"type": "session.mcp_servers_loaded", "data": {"servers": [{"status": "connected"}]}},
])
def test_malformed_server_records_fail_closed(copilot_gated, bad):
    ad = adapter("copilot", cfg.Config.load())
    st = parse(ad, bad, {"type": "assistant.message", "data": {"content": "hi"}})
    assert st.abort.startswith("ISOLATION_UNVERIFIED") and not st.mcp_seen


def test_a_malformed_call_id_fails_closed(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    st = parse(ad, SERVERS, {"type": "tool.execution_complete", "data": {"toolCallId": ["x"], "success": True}})
    assert st.abort.startswith("ISOLATION_UNVERIFIED")


def failed(call, text):
    return {"type": "tool.execution_complete", "data": {"toolCallId": call, "success": False,
                                                         "error": {"message": text, "code": "failure"}}}


def test_only_an_unavailable_tool_is_exempt(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    assert parse(ad, SERVERS, started("1", "bash"), failed("1", "Tool 'bash' does not exist."), RESULT).abort is None
    st = parse(ad, SERVERS, started("1", "bash"), failed("1", "exit code 1"))
    assert st.abort.startswith("ISOLATION_UNVERIFIED")
    st = parse(ad, SERVERS, started("1", "bash"), RESULT)  # never came back
    assert st.abort.startswith("ISOLATION_UNVERIFIED")


def test_a_trusted_working_directory_needs_trusted_snapshots(copilot_gated):
    conf = cfg.Config.load()
    repo = str(copilot_gated["repo"])
    (home(copilot_gated) / "config.json").write_text(json.dumps({"trustedFolders": [repo]}))
    problems = isolation.describe(copilot_gated["bus"], adapter("copilot", conf), "read-only", repo, repo)[1]
    assert any("trusts the turn's working directory" in p for p in problems)
    assert not describe(copilot_gated)[1]  # a turn elsewhere


def test_a_refused_real_turn_withdraws_the_evidence(copilot_gated):
    from agent_bus.peers import TurnResult
    fp = pass_isolation(copilot_gated, participant="copilot")
    g = gate(copilot_gated)
    assert g["ok"] and g["fingerprint"] == fp
    ad = adapter("copilot", cfg.Config.load())
    res = TurnResult(ok=False, refused=True, error="ISOLATION_UNVERIFIED: copilot loaded MCP server(s) x")
    lines = livecheck._real_refused(copilot_gated["bus"], ad, g, res)
    assert lines[0][0] == "FAIL" and not gate(copilot_gated)["ok"]
    assert livecheck._real_refused(copilot_gated["bus"], ad, g, TurnResult(ok=False, error="boom")) is None


# ------------------------------------------------------------- review t-7de840, pass 3 (copilot-neon-9..14)

def test_switching_the_active_account_is_a_change(copilot_gated):
    users = [{"host": "https://github.com", "login": "alice", "token": "never-kept"},
             {"host": "https://github.com", "login": "bob"}]
    state = home(copilot_gated) / "config.json"
    state.write_text(json.dumps({"logged_in_users": users, "last_logged_in_user": users[0]}))
    desc = describe(copilot_gated)[0]
    assert "never-kept" not in json.dumps(desc) and desc["copilot_sign_in"]["accounts"]["last_logged_in_user"]["login"] == "alice"
    pass_isolation(copilot_gated, participant="copilot")
    state.write_text(json.dumps({"logged_in_users": users, "last_logged_in_user": users[1]}))
    assert gate(copilot_gated)["changed"] == ["Copilot's sign-in (its accounts)"]


def test_a_relative_gh_config_dir_is_refused_anchored_or_not(copilot_gated, monkeypatch):
    monkeypatch.setenv("GH_CONFIG_DIR", "rel/gh")
    assert any("GitHub CLI's config directory" in p for p in describe(copilot_gated)[1])
    ad = adapter("copilot", cfg.Config.load())
    ad.launch_dir = str(copilot_gated["repo"])  # a worker's launch: the same answer as admission's (copilot-10)
    assert any("GitHub CLI's config directory" in p for p in doctor.copilot_policy(ad)["unaccounted"])


def test_a_gh_login_with_a_comment_is_read(copilot_gated):
    gh = copilot_gated["tmp"] / "config" / "gh"
    gh.mkdir(parents=True)
    (gh / "hosts.yml").write_text("github.com:\n    user: alice # mine\n    git_protocol: https\n")
    assert describe(copilot_gated)[0]["copilot_sign_in"]["gh"] == {"github.com": "alice"}


def test_a_start_that_cant_be_identified_fails_closed(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    st = parse(ad, SERVERS, {"type": "tool.execution_start", "data": {"toolCallId": "1", "toolName": ["bash"]}})
    assert st.abort.startswith("ISOLATION_UNVERIFIED")


def test_does_not_exist_in_a_tools_own_output_isnt_a_refusal(copilot_gated):
    ad = adapter("copilot", cfg.Config.load())
    st = parse(ad, SERVERS, started("1", "bash"), failed("1", "cat: x: No such file; path does not exist"))
    assert st.abort.startswith("ISOLATION_UNVERIFIED")
    st = parse(ad, SERVERS, started("1", "bash"), failed("1", "Tool 'sql' does not exist."))  # another tool's name
    assert st.abort.startswith("ISOLATION_UNVERIFIED")


@pytest.mark.parametrize("end", [
    [{"type": "assistant.message", "data": {"content": "done"}}],  # an exit with no result
    [{"type": "session.error", "data": {"message": "boom"}}, {**RESULT, "exitCode": 1}],
])
def test_an_open_unlisted_call_fails_the_turn_however_it_ends(copilot_gated, end):
    ad = adapter("copilot", cfg.Config.load())
    st = parse(ad, SERVERS, started("1", "bash"), *end)
    ad.end_check(st)  # Adapter._result runs it once the stream ends
    assert st.abort and st.abort.startswith("ISOLATION_UNVERIFIED")


def test_snake_case_trusted_folders_count_too(copilot_gated):
    from agent_bus import snapshot
    snapshot.root().mkdir(parents=True, exist_ok=True)
    (home(copilot_gated) / "config.json").write_text(json.dumps({"trusted_folders": [str(snapshot.root())]}))
    assert describe(copilot_gated)[0]["copilot_trusted"] is True


@pytest.mark.parametrize("var", ["XDG_CONFIG_HOME", "COPILOT_HOME", "GH_CONFIG_DIR"])
def test_a_relative_config_directory_is_refused_wherever_described(copilot_gated, monkeypatch, var):
    monkeypatch.setenv(var, "rel/dir")
    ad = adapter("copilot", cfg.Config.load())
    assert any(f"{var} 'rel/dir' is relative" in p for p in doctor.copilot_policy(ad)["unaccounted"])
    ad.launch_dir = str(copilot_gated["repo"])  # anchored, as doctor's and a worker's launches are (copilot-10)
    assert any(f"{var} 'rel/dir' is relative" in p for p in doctor.copilot_policy(ad)["unaccounted"])


@pytest.mark.parametrize("var", ["XDG_CONFIG_HOME", "COPILOT_HOME", "GH_CONFIG_DIR"])
def test_a_tilde_config_directory_counts_as_relative(copilot_gated, monkeypatch, var):
    # An environment value is never tilde-expanded, so the turn anchors ``~/dir`` like any
    # relative directory; the gate must not read it as $HOME/dir (copilot-neon-16).
    monkeypatch.setenv(var, "~/dir")
    ad = adapter("copilot", cfg.Config.load())
    assert any(f"{var} '~/dir' is relative" in p for p in doctor.copilot_policy(ad)["unaccounted"])


def test_a_copilot_stub_turn_runs_through_its_adapter(copilot_gated, monkeypatch):
    """codex-1 on PR #421: a Copilot live-check turn goes through CopilotAdapter.run with only
    Copilot's own hooks (the Antigravity check's never leak into it)."""
    import contextlib
    from agent_bus.peers import CopilotAdapter, TurnResult
    ran = []

    def run(self, prompt, cwd, timeout, emit, **kw):
        ran.append((self.agent, cwd, kw.get("add_dirs")))
        return TurnResult(ok=True, text="done", external_id="s-1")

    monkeypatch.setattr(CopilotAdapter, "run", run)
    conf = cfg.Config.load()
    prof = livecheck.profiles(copilot_gated["bus"], conf, "copilot", [])[0]
    with contextlib.ExitStack() as stack:
        t = livecheck._CopilotTurns(copilot_gated["bus"], conf, "copilot", prof, stack, "test", 0)
        res, seen = t.turn("fresh", [], t.copies[0])
    assert res.ok and ran == [("copilot", str(t.copies[0]), [str(t.added)])]
    assert seen["servers"] is None and seen["resumed"] is False
