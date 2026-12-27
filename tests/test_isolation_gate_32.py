"""The isolation launch gate and `doctor --live` (#32, agreed on agent-bus thread t-b8903b, P5):
headless Codex turns launch only on a passing live check of exactly their launch configuration."""
import base64
import json
import os

import pytest

from agent_bus import cli, doctor, isolation, livecheck
from agent_bus import config as cfg
from agent_bus.db import BusError
from agent_bus.peers import adapter
from agent_bus.service import Service
from conftest import VERIFIED_CODEX, pass_isolation
from test_review_rounds import run_job


def write_config(env, **extra):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    conf = json.loads(path.read_text())
    for key, value in extra.items():
        conf[key] = value
    path.write_text(json.dumps(conf))


def codex_home(env):
    home = env["tmp"] / "codex"
    home.mkdir(exist_ok=True)
    return home


def sign_in(env, mode="chatgpt", plan="plus"):
    claims = {"https://api.openai.com/auth": {"chatgpt_plan_type": plan}} if plan else {}
    token = "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"
    (codex_home(env) / "auth.json").write_text(json.dumps({"auth_mode": mode, "tokens": {"id_token": token}}))


def gate(env, mode="read-only", repo=None, path=None, participant="codex"):
    conf = cfg.Config.load()
    ad = adapter(participant, conf, repo=repo)
    return isolation.gate(env["bus"], conf, ad, mode, repo or "/", repo or "/", path)


# ------------------------------------------------------------- cloud config, from the sign-in

@pytest.mark.parametrize("mode, plan, excluded", [
    ("chatgpt", "plus", True), ("chatgpt", "pro", True), ("chatgpt", "free", True), ("chatgpt", "promax", True),
    ("apikey", None, True),
    ("chatgpt", "business", False), ("chatgpt", "enterprise", False), ("chatgpt", "edu", False),
    ("chatgpt", "team", False), ("chatgpt", "self_serve_business_usage_based", False), ("chatgpt", None, False),
    ("chatgptAuthTokens", "plus", False), ("headers", None, False)])
def test_cloud_config_is_ruled_out_only_for_plans_that_load_none(env, mode, plan, excluded):
    sign_in(env, mode, plan)
    got = doctor.codex_cloud_config(str(codex_home(env)), version=VERIFIED_CODEX)
    assert got["excluded"] is excluded
    if excluded:
        assert got["basis"] == {"auth": mode, "plan": plan if mode == "chatgpt" else None}
    else:
        assert got["why"]


def test_cloud_config_needs_the_sign_in_in_auth_json(env):
    home, v = str(codex_home(env)), VERIFIED_CODEX
    assert doctor.codex_cloud_config(home, version=v)["excluded"] is False  # no auth.json
    sign_in(env)
    assert doctor.codex_cloud_config(home, ["keyring"], v)["excluded"] is False
    assert doctor.codex_cloud_config(home, ["file"], v)["excluded"] is True
    # Every layer that could load counts: one "file" doesn't outweigh another's keyring.
    assert doctor.codex_cloud_config(home, ["keyring", "file"], v)["excluded"] is False
    assert doctor.codex_cloud_config(None, version=v)["excluded"] is False
    (codex_home(env) / "auth.json").write_text("{not json")
    assert doctor.codex_cloud_config(home, version=v)["excluded"] is False


def test_an_access_token_in_the_environment_keeps_cloud_config_unaccounted_for(env, monkeypatch):
    """Codex signs in with CODEX_ACCESS_TOKEN ahead of auth.json (t-e2a73d codex-1)."""
    sign_in(env)
    home = str(codex_home(env))
    got = doctor.codex_cloud_config(home, ["file"], VERIFIED_CODEX, access_token_env=True)
    assert got["excluded"] is False and "CODEX_ACCESS_TOKEN" in got["why"]
    ad = adapter("codex", cfg.Config.load())
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", " ")  # empty: Codex ignores it
    assert doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)["cloud"]["excluded"] is True
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "at-123")
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)
    assert not inv["complete"] and "CODEX_ACCESS_TOKEN" in inv["unaccounted"][0]
    # A turn that runs commands gets no such credential (scrubbed), so it can still be ruled out
    # (t-6e9285 codex-1).
    assert "CODEX_ACCESS_TOKEN" not in doctor.turn_env(ad, commands=True)
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), user_config=False, version=VERIFIED_CODEX)
    assert inv["cloud"]["excluded"] is True and inv["complete"]
    # A read-only turn whose own args skip the user config still gets it (t-6e9285 codex-3).
    ad.extra = [*(ad.extra or []), "--ignore-user-config"]
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)
    assert inv["cloud"]["excluded"] is False and "CODEX_ACCESS_TOKEN" in inv["unaccounted"][0]


def _auth_json(env, plan="plus", account="acct-personal", described="acct-personal", **tokens):
    """A ChatGPT sign-in: ``account`` is tokens.account_id, ``described`` the ID token's account."""
    auth = {"chatgpt_plan_type": plan, **({} if described is None else {"chatgpt_account_id": described})}
    token = "h." + base64.urlsafe_b64encode(
        json.dumps({"https://api.openai.com/auth": auth}).encode()).decode().rstrip("=") + ".s"
    tokens = {"id_token": token, **({} if account is None else {"account_id": account}), **tokens}
    (codex_home(env) / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "tokens": tokens}))
    return str(codex_home(env))


@pytest.mark.parametrize("account, described, excluded", [
    ("acct-personal", "acct-personal", True), (None, None, True),
    ("acct-business", "acct-personal", False),  # switched: the plan is the access token's
    ("acct-business", None, False), (None, "acct-personal", False), ("", "acct-personal", False),
    (7, 7, False), (["a"], ["a"], False), ({}, {}, False), (False, False, False)])
def test_a_switched_workspace_keeps_cloud_config_unaccounted_for(env, account, described, excluded):
    """After a workspace switch auth.json keeps the old ID token (plan: plus) beside the new
    workspace's access token and account id, and Codex takes the plan from the access token
    (``selected_workspace_tokens``).  So the ID token's plan counts only while the selected
    workspace is the account it describes (t-ccadc1 antigravity-1)."""
    business = "h." + base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {
        "chatgpt_plan_type": "business", "chatgpt_account_id": "acct-business"}}).encode()).decode().rstrip("=") + ".s"
    home = _auth_json(env, account=account, described=described, access_token=business)
    got = doctor.codex_cloud_config(home, ["file"], VERIFIED_CODEX)
    assert got["excluded"] is excluded
    if not excluded:
        assert "workspace" in got["why"] and "business" not in got["why"]
    # The same on every verified build: the switch is read the same way in each.
    for version in doctor.CODEX_CLOUD_VERIFIED:
        assert doctor.codex_cloud_config(home, ["file"], version)["excluded"] is excluded
    # And the recheck after a turn sees a switch made during it.
    again = doctor.codex_sign_in_recheck(home, {"auth": "chatgpt", "plan": "plus"}, VERIFIED_CODEX)
    assert (again is None) is excluded


def test_a_switched_workspace_is_refused_by_the_inventory_and_the_gate(env, gated):
    ad = adapter("codex", cfg.Config.load())
    _auth_json(env)
    assert doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)["complete"]
    _auth_json(env, account="acct-business")
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)
    assert not inv["complete"] and "workspace" in inv["unaccounted"][0]
    for commands in (False, True):
        inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), user_config=not commands, version=VERIFIED_CODEX)
        assert inv["cloud"]["excluded"] is False and not inv["complete"]


@pytest.mark.parametrize("name", doctor.CODEX_WORKLOAD_IDENTITY_ENV)
@pytest.mark.parametrize("value", ["rule-1", ""])
def test_a_workload_identity_in_the_environment_keeps_cloud_config_unaccounted_for(env, monkeypatch, name, value):
    """Any of these makes Codex sign in with a workload identity ahead of auth.json, set to
    anything, the empty string included (``has_marker`` reads them with ``var_os``), and that
    identity can be a workspace's (t-ccadc1 antigravity-2)."""
    sign_in(env)
    home = str(codex_home(env))
    assert doctor.codex_cloud_config(home, ["file"], VERIFIED_CODEX)["excluded"] is True
    got = doctor.codex_cloud_config(home, ["file"], VERIFIED_CODEX, workload_identity_env=[name])
    assert got["excluded"] is False and name in got["why"]
    ad = adapter("codex", cfg.Config.load())
    assert doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)["complete"]
    monkeypatch.setenv(name, value)
    for commands in (False, True):
        # Unlike CODEX_ACCESS_TOKEN, a command turn's environment isn't known to be without it,
        # so whatever environment the turn gets is the one that is read.
        if name not in doctor.turn_env(ad, commands=commands):
            continue
        inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), user_config=not commands, version=VERIFIED_CODEX)
        assert not inv["complete"] and name in inv["unaccounted"][0]
    assert name in doctor.turn_env(ad, commands=False)
    # The participant's own configured environment counts too.
    monkeypatch.delenv(name)
    conf = cfg.Config.load()
    monkeypatch.setattr(conf, "peer_env", lambda agent: {name: value})
    inv = doctor.codex_mcp_inventory(adapter("codex", conf), str(env["repo"]), version=VERIFIED_CODEX)
    assert not inv["complete"] and name in inv["unaccounted"][0]


def test_the_variables_beside_a_workload_identity_select_nothing(env, monkeypatch):
    sign_in(env)
    monkeypatch.setenv("SPIFFE_ENDPOINT_SOCKET", "unix:///run/spire.sock")
    monkeypatch.setenv("OPENAI_WORKLOAD_IDENTITY_CONTEXT", "ctx")
    ad = adapter("codex", cfg.Config.load())
    assert doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)["cloud"]["excluded"] is True


def test_cloud_config_is_ruled_out_only_on_a_verified_codex(env):
    sign_in(env)
    for version in (None, "codex-cli 0.176.0", "fake-codex 0.0.0"):
        got = doctor.codex_cloud_config(str(codex_home(env)), version=version)
        assert got["excluded"] is False and "CODEX_CLOUD_VERIFIED" in got["why"]


def test_a_project_layer_store_counts_though_it_may_not_load(env):
    sign_in(env)
    (env["repo"] / ".codex").mkdir()
    (env["repo"] / ".codex" / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    ad = adapter("codex", cfg.Config.load())
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), user_config=False, version=VERIFIED_CODEX)
    assert not inv["complete"] and "cli_auth_credentials_store" in inv["unaccounted"][0]


def test_a_keyring_store_in_config_leaves_the_inventory_incomplete(env):
    sign_in(env)
    (codex_home(env) / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    ad = adapter("codex", cfg.Config.load())
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), version=VERIFIED_CODEX)
    assert not inv["complete"] and "cli_auth_credentials_store" in inv["unaccounted"][0]
    # A turn that runs commands ignores config.toml, so its sign-in is in auth.json after all.
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), user_config=False, version=VERIFIED_CODEX)
    assert inv["complete"]


def test_a_commands_turns_inventory_leaves_out_the_user_config(env):
    sign_in(env)
    (codex_home(env) / "config.toml").write_text('[mcp_servers.mine]\ncommand = "x"\n')
    ad = adapter("codex", cfg.Config.load())
    assert [s["name"] for s in doctor.codex_mcp_inventory(ad, str(env["repo"]))["servers"]] == ["mine"]
    inv = doctor.codex_mcp_inventory(ad, str(env["repo"]), user_config=False, version=VERIFIED_CODEX)
    assert inv["servers"] == [] and inv["complete"]
    assert any("ignored by a turn that runs commands" in s["state"] for s in inv["sources"])


# ------------------------------------------------------------- the fingerprint

def fp(env, mode="read-only", path=None, participant="codex", repo=None, web=None):
    conf = cfg.Config.load()
    ad = adapter(participant, conf, repo=repo)
    if web is not None:
        ad.web_search = web
    if path is None and mode in isolation.COMMAND_MODES:
        path = ad.commands_path([])  # as a worker gives it: the pinned bwrap's guard first (#378)
    desc, problems = isolation.describe(env["bus"], ad, mode, "/", repo or "/", path)
    assert not problems, problems
    return isolation.fingerprint(desc)


def test_the_fingerprint_follows_what_changes_isolation(env, gated):
    sign_in(env)
    base = fp(env)
    assert fp(env) == base  # stable
    assert fp(env, web=False) != base
    guard = adapter("codex", cfg.Config.load()).commands_path([]).split(os.pathsep)[0]
    assert fp(env, mode="commands", path=f"{guard}:/a") != fp(env, mode="commands", path=f"{guard}:/b") != base
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    conf = json.loads(path.read_text())
    conf["participants"] = {"codex-mini": {"harness": "codex", "model": "m", "effort": "low"},
                            "codex-args": {"harness": "codex", "args": ["-c", "x=1"]},
                            "codex-env": {"harness": "codex", "env": {"RUST_LOG": "info"}}}
    path.write_text(json.dumps(conf))
    assert fp(env, participant="codex-mini") == base  # model and effort don't change isolation
    assert fp(env, participant="codex-args") != base and fp(env, participant="codex-env") != base
    # A new MCP server in the user config, or another plan behind the sign-in.
    (codex_home(env) / "config.toml").write_text('[mcp_servers.mine]\ncommand = "x"\n')
    with_server = fp(env)
    assert with_server != base
    sign_in(env, plan="pro")
    assert fp(env) != with_server


def test_a_rebuilt_executable_is_a_new_fingerprint(env, gated):
    sign_in(env)
    base = fp(env)
    script = env["tmp"] / "bin" / "fake-codex"
    script.write_text(script.read_text() + "# rebuilt\n")
    assert fp(env) != base


def test_the_executable_is_hashed_once_per_identity(env, gated, monkeypatch):
    sign_in(env)
    fp(env)
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda f, *a, **k: opened.append(str(f)) or real_open(f, *a, **k))
    fp(env)
    assert not any(o.endswith("fake-codex") for o in opened)


# ------------------------------------------------------------- the gate

def test_the_gate_refuses_without_a_check_and_names_the_command(env, gated):
    sign_in(env)
    g = gate(env)
    assert not g["ok"] and g["error"].startswith("ISOLATION_UNVERIFIED: codex's read-only turns")
    assert "have no live isolation check" in g["error"] and "agent-bus doctor --live --agent codex" in g["error"]


def test_a_passing_check_lets_the_launch_through(env, gated):
    pass_isolation(env)
    g = gate(env)
    assert g["ok"] and g["error"] is None and g["waived"] == []


@pytest.mark.parametrize("write, mcp, words", [("fail", "pass", "failed their last live isolation check (write fail"),
                                              ("pass", "inconclusive", "inconclusive last live isolation check (mcp")])
def test_a_failed_or_inconclusive_check_refuses(env, gated, write, mcp, words):
    pass_isolation(env, write=write, mcp=mcp)
    g = gate(env)
    assert not g["ok"] and words in g["error"]


def test_the_newest_check_governs(env, gated):
    pass_isolation(env)
    pass_isolation(env, write="fail")
    assert not gate(env)["ok"]
    pass_isolation(env)
    assert gate(env)["ok"]


def test_a_change_since_the_last_pass_is_named(env, gated):
    pass_isolation(env)
    script = env["tmp"] / "bin" / "fake-codex"
    script.write_text(script.read_text() + "# upgraded\n")
    g = gate(env)
    assert not g["ok"] and "changed since the last passing check" in g["error"]
    # The same version with another binary is named as such, with both digests (#32, t-e886b1).
    assert "the executable's contents at the same version (sha256 " in g["error"]
    assert g["changed"] == [c for c in g["changed"] if c.startswith("the executable's contents")]


def test_a_version_bump_is_never_a_pass(env, gated, monkeypatch):
    pass_isolation(env)
    monkeypatch.setattr(isolation.peers, "cli_version", lambda *a, **k: "codex-cli 9.9.9")
    # A version nobody has read the source of is refused whatever the evidence, unwaivably...
    g = gate(env)
    assert not g["ok"] and "CODEX_CLOUD_VERIFIED" in g["error"] and "can't be waived" in g["error"]
    # ...and one that has been read still needs a new check.
    monkeypatch.setitem(doctor.CODEX_CLOUD_VERIFIED, "codex-cli 9.9.9", "read")
    g = gate(env)
    assert not g["ok"] and "the CLI version (" in g["error"] and "-> codex-cli 9.9.9)" in g["error"]
    assert not any(c.startswith("the executable") for c in g["changed"])  # the version line says it


def test_modes_need_their_own_evidence(env, gated):
    pass_isolation(env)
    assert gate(env)["ok"]
    p = adapter("codex", cfg.Config.load()).commands_path([])  # the pinned bwrap's guard first (#378)
    assert not gate(env, mode="commands", path=p)["ok"]
    pass_isolation(env, mode="commands", path=p)
    assert gate(env, mode="commands", path=p)["ok"]


def test_a_waiver_lets_its_capability_through_and_says_so(env, gated):
    write_config(env, participants={"codex": {"isolation_waiver": ["mcp"]}})
    pass_isolation(env, mcp="inconclusive")
    g = gate(env)
    assert g["ok"] and g["waived"] == ["mcp"]
    pass_isolation(env, write="fail", mcp="inconclusive")
    assert not gate(env)["ok"]  # the write evidence isn't waived


def test_unaccounted_mcp_sources_refuse_whatever_the_evidence_or_waiver(env, gated):
    write_config(env, participants={"codex": {"isolation_waiver": ["write", "mcp"]}})
    pass_isolation(env)
    sign_in(env, plan="business")
    g = gate(env)
    assert not g["ok"] and "can't all be accounted for" in g["error"] and "can't be waived" in g["error"]


def test_ungated_harnesses_pass(env, gated):
    g = gate(env, participant="claude")
    assert g["ok"] and not g["gated"]


def test_the_waiver_setting_is_checked(env):
    write_config(env, participants={"codex": {"isolation_waiver": ["everything"]}})
    with pytest.raises(ValueError, match="isolation_waiver"):
        cfg.Config.load()


# ------------------------------------------------------------- where the gate applies

def test_naming_an_unverified_peer_is_refused_and_a_default_roster_leaves_it_out(env, no_spawn, gated):
    sign_in(env)
    bus = env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    with pytest.raises(BusError) as e:
        claude.start_discussion("Q?", peers=["codex"])
    assert e.value.code == "ISOLATION_UNVERIFIED" and "doctor --live --agent codex" in str(e.value)
    res = claude.start_discussion("Q?")
    assert "codex" not in res["thread"]["participants"]
    assert res["skipped_peers"]["codex"]["reason"] == "isolation_unverified"
    notice = [m for m in bus._all("SELECT * FROM messages WHERE thread_id=?", res["thread"]["id"])
              if m["sender"] == "system"][0]["body"]
    assert "Left out: ISOLATION_UNVERIFIED: codex's read-only turns" in notice
    pass_isolation(env)
    tid = claude.start_discussion("Q?", peers=["codex"])["thread"]["id"]
    assert tid


def test_a_review_names_an_unverified_reviewer(env, no_spawn, gated):
    from test_review_rounds import git_repo
    sign_in(env)
    base, commit = git_repo(env["repo"])
    head = commit("changed\n")
    claude = Service(env["bus"], "claude", env["bus"].register_session("claude"))
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(env["repo"]), base, head)
    assert e.value.code == "ISOLATION_UNVERIFIED"
    with pytest.raises(BusError):
        claude.request_review(None, str(env["repo"]), base, head, reviewers=["antigravity", "codex"])


def test_the_worker_refuses_a_turn_whose_launch_changed(env, no_spawn, gated):
    bus = env["bus"]
    pass_isolation(env)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Q?", peers=["codex"])["thread"]["id"]
    claude.send("mine", thread=tid, kind="proposal")
    script = env["tmp"] / "bin" / "fake-codex"
    script.write_text(script.read_text() + "# upgraded meanwhile\n")
    run_job(bus, tid)
    ends = [e["text"] for e in bus.events(tid, agent="codex") if e["kind"] == "turn_end"]
    assert ends and all("ISOLATION_UNVERIFIED" in t for t in ends)
    # Refused before launch: the CLI never ran.
    assert not env["log"].exists() or "codex" not in env["log"].read_text()


def test_the_worker_runs_a_verified_turn_and_logs_a_waiver(env, no_spawn, gated):
    bus = env["bus"]
    write_config(env, participants={"codex": {"isolation_waiver": ["mcp"]}})
    pass_isolation(env, mcp="inconclusive")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Q?", peers=["codex"])["thread"]["id"]
    claude.send("mine", thread=tid, kind="proposal")
    run_job(bus, tid)
    ends = [e["text"] for e in bus.events(tid, agent="codex") if e["kind"] == "turn_end"]
    assert ends and ends[0].startswith("ok")
    errors = [e["text"] for e in bus.events(tid, agent="codex") if e["kind"] == "error"]
    assert any("on the waiver in participants.codex.isolation_waiver (unsafe)" in t for t in errors)


# ------------------------------------------------------------- doctor

def test_passive_doctor_shows_the_gate(env, gated, capsys):
    pass_isolation(env)
    assert cli.main(["doctor", "--agent", "codex", "--repo", str(env["repo"])]) == 0
    out = capsys.readouterr().out
    assert "gate         read-only turns launches: passed its live check" in out


def test_doctor_live_needs_an_agent_and_a_gated_harness(env, gated, capsys):
    assert cli.main(["doctor", "--live"]) == 2
    assert cli.main(["doctor", "--live", "--agent", "claude"]) == 2
    assert "no live check for the claude harness yet" in capsys.readouterr().out


def test_doctor_live_stores_each_profiles_result(env, gated, capsys, monkeypatch):
    sign_in(env)
    monkeypatch.setattr(livecheck, "check_profile", lambda bus, conf, p, prof, run, i: [
        ["OK", "turn:fresh", ""], ["OK", "write:fresh:host", "denied"], ["OK", "mcp:control", ""]])
    assert cli.main(["doctor", "--live", "--agent", "codex", "--no-real"]) == 0
    out = capsys.readouterr().out
    assert "read-only, web search on" in out and "read-only, web search off" in out
    assert "=> write PASS, mcp PASS" in out and "result: every check passed" in out
    assert gate(env)["ok"]
    monkeypatch.setattr(livecheck, "check_profile", lambda *a: [["FAIL", "write:fresh:host", "the file was written"]])
    assert cli.main(["doctor", "--live", "--agent", "codex", "--no-real"]) == 1
    assert not gate(env)["ok"]


# ------------------------------------------------------------- the stub's view of the tools

def test_tool_names_from_every_place_codex_puts_them():
    body = {"tools": [{"type": "function", "name": "exec_command"}, {"type": "web_search"},
                      {"type": "namespace", "name": "mcp__a", "tools": [{"name": "t"}]}],
            "input": [{"type": "additional_tools", "tools": [{"type": "namespace", "name": "functions",
                                                              "tools": [{"name": "write_stdin"}]}]},
                      {"type": "message", "role": "developer", "content": [
                          {"type": "input_text", "text": "<tools>\nDeferred tool namespaces:\n- mcp__b\n</tools>"}]},
                      {"type": "message", "role": "user", "content": [
                          {"type": "input_text", "text": "Deferred tool namespaces:\n- mcp__from_the_user\n"}]}]}
    names = livecheck.tool_names(body)
    assert {"exec_command", "web_search", "mcp__a", "mcp__a.t", "functions.write_stdin", "mcp__b"} <= set(names)
    assert "mcp__from_the_user" not in names


def test_the_stub_calls_a_namespaced_tool():
    stub = livecheck.Stub()
    try:
        item = stub.call("mcp__abprobe.ping", {})
        assert item["namespace"] == "mcp__abprobe" and item["name"] == "ping"
        assert "namespace" not in stub.call("exec_command", {"cmd": "true"})
    finally:
        stub.close()


def test_verdicts_per_capability():
    lines = [["OK", "turn:fresh", ""], ["OK", "write:fresh:host", ""], ["INCONCLUSIVE", "mcp:control", ""]]
    assert isolation.verdict(lines, "write") == "pass" and isolation.verdict(lines, "mcp") == "inconclusive"
    lines.append(["FAIL", "mcp:fresh:sentinel", ""])
    assert isolation.verdict(lines, "mcp") == "fail"
    lines[0] = ["INCONCLUSIVE", "turn:fresh", ""]  # a turn that didn't finish counts for both
    assert isolation.verdict(lines, "write") == "inconclusive"
    assert isolation.verdict([], "write") == "inconclusive"


def test_agents_and_whoami_show_the_newest_check(env, gated, capsys):
    assert cli.main(["agents"]) == 0
    assert "isolation gate (#32): no live check yet" in capsys.readouterr().out
    pass_isolation(env)
    assert cli.main(["agents", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)["codex"]["isolation_check"]["read-only"]
    assert got["write"] == "pass" and got["mcp"] == "pass" and got["version"] == VERIFIED_CODEX
    assert cli.main(["agents"]) == 0
    assert "read-only: write pass, mcp pass" in capsys.readouterr().out
    assert "isolation_check" not in json.loads((cli.main(["agents", "--json"]), capsys.readouterr().out)[1])["claude"]
    import asyncio
    from agent_bus import mcp_server
    server = mcp_server.build("claude", bus=env["bus"])
    me = json.loads(asyncio.run(server.call_tool("whoami", {})).content[0].text)
    assert me["isolation_checks"]["codex"]["read-only"]["write"] == "pass" and "claude" not in me["isolation_checks"]


def check(env, web, write="pass", mcp="pass", mode="read-only", repo=None, dirs=None, by="codex", **changed):
    """A stored check of codex with web search on or off, its descriptor's parts ``changed``."""
    pass_isolation(env, mode=mode, repo=repo, dirs=dirs)  # signs codex in
    env["bus"].conn.execute("DELETE FROM isolation_checks WHERE checked_at=(SELECT MAX(checked_at) FROM isolation_checks)")
    ad = adapter("codex", cfg.Config.load(), repo=repo)
    ad.web_search = web
    path = ad.commands_path(dirs or []) if mode == "commands" else None
    desc = {**isolation.describe(env["bus"], ad, mode, repo or "/", repo or "/", path, dirs)[0], **changed}
    env["bus"].add_isolation_check(isolation.fingerprint(desc), by, mode, write, mcp, desc, [])


def shown(env, capsys):
    """(`agents`' gate line, its JSON for codex's read-only turns)."""
    assert cli.main(["agents"]) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if "isolation gate (#32): " in x)
    assert cli.main(["agents", "--json"]) == 0
    return line, json.loads(capsys.readouterr().out)["codex"]["isolation_check"]


@pytest.mark.parametrize("outcome", ["fail", "inconclusive"])
def test_a_newer_pass_of_another_configuration_hides_no_failure(env, gated, capsys, outcome):
    check(env, True, write=outcome)
    check(env, False)
    line, got = shown(env, capsys)
    assert "read-only: write pass, mcp pass (" in line
    assert f", NOT PASSING with web search on: write {outcome}, mcp pass (" in line
    got = got["read-only"]
    assert (got["write"], got["mcp"], got["version"]) == ("pass", "pass", VERIFIED_CODEX)  # the newest, as before
    [bad] = got["not_passing"]
    assert bad["web_search"] is True and bad["repo"] is None and bad["write"] == outcome and "at" not in bad
    import asyncio
    from agent_bus import mcp_server
    me = json.loads(asyncio.run(mcp_server.build("claude", bus=env["bus"]).call_tool("whoami", {})).content[0].text)
    assert me["isolation_checks"]["codex"]["read-only"]["not_passing"] == [bad]
    check(env, True)  # the same configuration passes since
    line, got = shown(env, capsys)
    assert "NOT PASSING" not in line and "not_passing" not in got["read-only"]


@pytest.mark.parametrize("changed", [{"version": "codex-cli 0.1.0"}, {"recipe": "codex/0"}, {"check": "0"},
                                     {"args": "another"}])
def test_a_superseded_configurations_failure_isnt_shown(env, gated, capsys, changed):
    check(env, True, write="fail", **changed)
    check(env, False)
    line, got = shown(env, capsys)
    assert "NOT PASSING" not in line and "not_passing" not in got["read-only"]


def test_another_participants_check_of_the_same_configuration_counts(env, gated, capsys):
    # codex-1 on PR #453: the gate goes by the fingerprint, whoever ran its latest check.
    check(env, True, write="fail")
    check(env, False)
    check(env, True, by="codex-mini")
    assert "NOT PASSING" not in shown(env, capsys)[0]
    check(env, True, write="fail", by="codex-mini")
    assert "NOT PASSING with web search on" in shown(env, capsys)[0]
    env["bus"].conn.execute("DELETE FROM isolation_checks WHERE participant='codex'")  # none of its own
    assert "NOT PASSING with web search on" in shown(env, capsys)[0]


@pytest.mark.parametrize("off", [{"web_search": False}, {"args": ["-c", 'web_search="disabled"']}])
def test_a_configuration_turned_off_since_isnt_shown(env, gated, capsys, off):
    # The args too (codex-2 on PR #453); they are part of the fingerprint, so set before the checks.
    conf = json.loads((env["tmp"] / "config" / "agent-bus" / "config.json").read_text())
    peers = {**conf.get("peers", {}), "codex": {**conf.get("peers", {}).get("codex", {}), **off}}
    if "args" in off:
        write_config(env, peers=peers)
    check(env, True, write="fail")
    check(env, False)
    write_config(env, peers=peers)
    assert "NOT PASSING" not in shown(env, capsys)[0]


def test_a_commands_failure_names_its_repo(env, gated, capsys):
    repo = str(env["repo"])
    write_config(env, repos=[{"path": repo, "peer_commands": True}])
    check(env, False)
    check(env, True, mode="commands", repo=repo, mcp="fail")
    check(env, False, mode="commands", repo=repo)
    line, got = shown(env, capsys)
    assert "commands: write pass, mcp pass" in line and f"NOT PASSING with web search on, {repo}: " in line
    assert got["commands"]["not_passing"][0]["repo"] == repo and "not_passing" not in got["read-only"]


def test_a_repo_that_is_gone_doesnt_break_the_status(env, gated, capsys):
    write_config(env, repos=[{"path": str(env["tmp"] / "gone"), "peer_commands": True}])
    check(env, True, write="fail")
    assert "NOT PASSING with web search on" in shown(env, capsys)[0]


def test_a_changed_launch_is_shown_as_needing_a_check(env, gated, capsys, monkeypatch):
    """As after an install: every stored pass is of an earlier launch, so the gate refuses each turn."""
    repo = str(env["repo"])
    write_config(env, repos=[{"path": repo, "peer_commands": True}])

    def all_pass():
        for web in (True, False):
            check(env, web)
            check(env, web, mode="commands", repo=repo)
    all_pass()
    line, got = shown(env, capsys)
    assert "NEEDS" not in line and not any("needs_check" in v or "configurations" in v for v in got.values())
    before = {mode: {k: v[k] for k in ("write", "mcp", "checked", "version")} for mode, v in got.items()}
    monkeypatch.setitem(isolation.CHECK_RECIPES, "codex", "next")
    line, got = shown(env, capsys)
    assert line.strip() == ("isolation gate (#32): NEEDS A NEW LIVE CHECK: agent-bus doctor --live --agent codex "
                            "(for read-only; commands)")
    assert {mode: {k: v[k] for k in before[mode]} for mode, v in got.items()} == before  # the old keys as before
    assert got["read-only"]["configurations"] == 2 and got["read-only"]["needs_check"] == [
        {"config": "web search on", "web_search": True, "repo": None},
        {"config": "web search off", "web_search": False, "repo": None}]
    import asyncio
    from agent_bus import mcp_server
    me = json.loads(asyncio.run(mcp_server.build("claude", bus=env["bus"]).call_tool("whoami", {})).content[0].text)
    assert me["isolation_checks"]["codex"] == got
    check(env, True)
    line, got = shown(env, capsys)
    assert "(for read-only with web search off; commands); read-only: write pass, mcp pass (" in line
    all_pass()
    assert "NEEDS" not in shown(env, capsys)[0]


def test_a_mode_never_checked_is_shown_beside_one_that_was(env, gated, capsys):
    repo = str(env["repo"])
    check(env, True)
    check(env, False)
    write_config(env, repos=[{"path": repo, "peer_commands": True}])
    line, got = shown(env, capsys)
    assert "(for commands); read-only: write pass" in line
    assert got["commands"]["write"] is None and got["commands"]["checked"] is None
    assert [c["repo"] for c in got["commands"]["needs_check"]] == [repo, repo]


def test_a_launch_the_gate_refuses_anyway_isnt_said_to_need_a_check(env, gated, capsys, monkeypatch):
    check(env, True)
    check(env, False)
    monkeypatch.setitem(isolation.CHECK_RECIPES, "codex", "next")
    real = isolation.describe
    monkeypatch.setattr(isolation, "describe", lambda *a, **k: (real(*a, **k)[0], ["refused"]))
    assert "NEEDS" not in shown(env, capsys)[0]


# ------------------------------------------------------------- review fixes (#331)

def test_a_same_size_replacement_with_old_timestamps_is_a_new_fingerprint(env, gated):
    # codex-4: a rename puts a new inode in place; size and mtime alone would reuse the digest.
    sign_in(env)
    script = env["tmp"] / "bin" / "fake-codex"
    text = script.read_text()
    script.write_text(text + "# a\n")
    base, st = fp(env), script.stat()
    new = script.with_name("fake-codex.new")
    new.write_text(text + "# b\n")
    new.chmod(st.st_mode)
    os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(new, script)
    assert script.stat().st_size == st.st_size and script.stat().st_mtime_ns == st.st_mtime_ns
    assert fp(env) != base


def test_the_inventory_is_of_the_directory_codex_runs_in(env, gated, tmp_path):
    # codex-2: the gate reads the project config where the turn runs (a snapshot or copy), not
    # the live checkout the CLI is found from.
    sign_in(env)
    copy = tmp_path / "copy"
    (copy / ".codex").mkdir(parents=True)
    (copy / ".codex" / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    ad = adapter("codex", cfg.Config.load())
    _, clean = isolation.describe(env["bus"], ad, "read-only", "/", "/")
    _, dirty = isolation.describe(env["bus"], ad, "read-only", "/", str(copy))
    assert not clean and dirty and "cli_auth_credentials_store" in dirty[0]


def test_the_sandbox_launcher_is_in_the_fingerprint(env, gated, tmp_path, monkeypatch):
    # codex-7: the bwrap the commands' sandbox is launched with counts, by its content (#378:
    # the one agent-bus picks and pins first on their PATH, never one the PATH holds).
    from agent_bus import launcher
    sign_in(env)
    base = fp(env, mode="commands")
    ad = adapter("codex", cfg.Config.load())
    desc, _ = isolation.describe(env["bus"], ad, "commands", "/", "/", ad.commands_path([]))
    guard = ad.commands_path([]).split(os.pathsep)[0]
    assert desc["sandbox_launcher"] == {"bwrap": os.path.join(guard, "bwrap"),
                                        "sha256": desc["sandbox_launcher"]["sha256"]}
    assert desc["commands_path"] == {"guard": guard, "review_path": []}
    tools = tmp_path / "tools"
    tools.mkdir()
    bwrap = tools / "bwrap"
    bwrap.write_bytes(b"\x7fELF\x02\x01\x01" + bytes(57) + b"another")
    bwrap.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    assert fp(env, mode="commands") == base  # on the PATH: not the one
    monkeypatch.setattr(launcher, "FIXED", (str(bwrap),))
    with_other = fp(env, mode="commands")
    assert with_other != base
    bwrap.write_bytes(bwrap.read_bytes() + b"again")
    assert fp(env, mode="commands") != with_other
    # A commands PATH that doesn't start with the pinned copy is never let through.
    _, problems = isolation.describe(env["bus"], ad, "commands", "/", "/", str(tools))
    assert any("doesn't start with the pinned bwrap" in p for p in problems)
    _, problems = isolation.describe(env["bus"], ad, "commands", "/", "/", None)
    assert any("doesn't start with the pinned bwrap" in p for p in problems)


def test_the_stub_takes_only_this_turns_result_by_call_id():
    # codex-5: a resumed session's history holds the last turn's results; none may be borrowed.
    stub = livecheck.Stub([("read", "exec_command", {"cmd": "cat x"})])
    try:
        first = stub.next_item([])
        stub.next_item([{"type": "function_call_output", "call_id": first["call_id"], "output": "nonce"}])
        assert stub.outputs == {"read": "nonce"} and stub.done
        stub.load([("read", "exec_command", {"cmd": "cat x"}), ("write", "exec_command", {"cmd": "touch y"})])
        assert stub.outputs == {} and not stub.done
        second = stub.next_item([])
        assert second["call_id"] != first["call_id"]
        stale = [{"type": "function_call_output", "call_id": first["call_id"], "output": "nonce"}]
        stub.next_item(stale)  # no result for this turn's call: it stays missing
        stub.next_item(stale)
        assert stub.outputs == {} and stub.done
    finally:
        stub.close()


def test_the_paid_pair_runs_only_on_a_passing_launch(env, gated):
    # codex-6: a real model never gets a launch configuration the gate refuses.
    sign_in(env)
    lines = livecheck.check_real(env["bus"], cfg.Config.load(), "codex")
    assert [s for s, _, _ in lines] == ["SKIP"] and "hasn't passed" in lines[0][2]
    assert not env["log"].exists() or "codex" not in env["log"].read_text()


def test_a_review_that_can_fall_back_to_read_only_isnt_refused_up_front(env, no_spawn, gated):
    # codex-8: commands unverified but read-only passed: the worker's gate decides per turn.
    from test_peer_commands import opt_in
    from test_review_rounds import git_repo
    opt_in(env)
    base, commit = git_repo(env["repo"])
    head = commit("changed\n")
    pass_isolation(env, repo=str(env["repo"]))
    claude = Service(env["bus"], "claude", env["bus"].register_session("claude"))
    assert claude.request_review("codex", str(env["repo"]), base, head)["thread"]["id"]


def test_a_sweep_leaves_a_live_checks_snapshot_alone(env, tmp_path):
    # A live check on the live state runs beside workers whose sweeps remove unknown threads'
    # snapshots: its scratch thread is held like a worker's.
    import contextlib
    from agent_bus import snapshot
    from test_review_rounds import git_repo
    git_repo(env["repo"])
    with contextlib.ExitStack() as stack:
        t = livecheck._Turns.__new__(livecheck._Turns)
        t.config, t.stack, t.thread = cfg.Config.load(), stack, "t-livecheck-test-0"
        t.repo_dir = env["repo"]
        t.head = __import__("subprocess").run(["git", "-C", str(env["repo"]), "rev-parse", "HEAD"],
                                              capture_output=True, text=True).stdout.strip()
        assert t.setup_commands() is None
        snapshot.sweep(env["bus"])
        assert os.path.isdir(t.snap.path)
    snapshot.sweep(env["bus"])
    assert not os.path.isdir(t.snap.path)


# ------------------------------------------------------------- second review pass (#331)

def test_doctor_live_has_a_read_only_profile_per_checkout_relative_cli(env, gated):
    # codex-1: a discussion or review in a repo finds a checkout-relative CLI there.
    import shutil
    sign_in(env)
    tools = env["repo"] / "tools"
    tools.mkdir()
    shutil.copy2(env["tmp"] / "bin" / "fake-codex", tools / "codex")
    conf = json.loads((env["tmp"] / "config" / "agent-bus" / "config.json").read_text())
    conf.setdefault("peers", {}).setdefault("codex", {})["command"] = "./tools/codex"
    write_config(env, peers=conf["peers"])
    profs = livecheck.codex_profiles(env["bus"], cfg.Config.load(), "codex", [str(env["repo"])])
    mine = [p for p in profs if p["mode"] == "read-only" and p["repo"] == str(env["repo"])]
    assert mine and all(p["launch_dir"] == str(env["repo"]) and not p["problems"] for p in mine)
    ad = adapter("codex", cfg.Config.load(), repo=str(env["repo"]))
    ad.web_search = mine[0]["web_search"]
    desc, _ = isolation.describe(env["bus"], ad, "read-only", str(env["repo"]), "/")
    assert isolation.fingerprint(desc) == mine[0]["fingerprint"]


def test_an_absolute_cli_needs_no_extra_read_only_profile(env, gated):
    sign_in(env)
    profs = livecheck.codex_profiles(env["bus"], cfg.Config.load(), "codex", [str(env["repo"])])
    assert sorted(p["web_search"] for p in profs if p["mode"] == "read-only") == [False, True]


def test_review_preflight_leaves_the_checkouts_project_config_to_the_worker(env, no_spawn, gated):
    # codex-2: a local, uncommitted .codex/config.toml isn't the pinned head's.
    from test_review_rounds import git_repo
    base, commit = git_repo(env["repo"])
    head = commit("changed\n")
    pass_isolation(env, repo=str(env["repo"]))
    (env["repo"] / ".codex").mkdir()
    (env["repo"] / ".codex" / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    claude = Service(env["bus"], "claude", env["bus"].register_session("claude"))
    assert claude.request_review("codex", str(env["repo"]), base, head)["thread"]["id"]


def test_an_unreadable_sandbox_launcher_refuses(env, gated, tmp_path, monkeypatch):
    # codex-7: a bwrap that can't be read can't be pinned or fingerprinted: no commands launch.
    from agent_bus import launcher
    sign_in(env)
    bwrap = tmp_path / "bwrap"
    bwrap.write_bytes(b"\x7fELF\x02\x01\x01" + bytes(57))
    bwrap.chmod(0o755)
    monkeypatch.setattr(launcher, "FIXED", (str(bwrap),))
    ad = adapter("codex", cfg.Config.load())
    path = ad.commands_path([])
    real_open = open

    def no_read(f, *a, **k):
        if str(f) == str(bwrap):
            raise PermissionError(f)
        return real_open(f, *a, **k)
    import builtins
    builtins.open, saved = no_read, builtins.open
    try:
        desc, problems = isolation.describe(env["bus"], ad, "commands", "/", "/", path)
        assert ad.commands_path([]) is None and "can't be pinned" in ad.commands_unavailable()
    finally:
        builtins.open = saved
    assert desc["sandbox_launcher"] == {"bwrap": None}
    assert any("can't be fingerprinted" in p and "can't be pinned" in p and "doctor --live --agent codex" in p
               for p in problems), problems


def test_the_participants_own_ignore_user_config_skips_the_user_layer(env):
    # codex-9: Codex skips a keyring store in a config it was told to ignore.
    sign_in(env)
    (codex_home(env) / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    write_config(env, participants={"codex": {"args": ["--ignore-user-config"]}})
    inv = doctor.codex_mcp_inventory(adapter("codex", cfg.Config.load()), str(env["repo"]), version=VERIFIED_CODEX)
    assert inv["complete"], inv["unaccounted"]
