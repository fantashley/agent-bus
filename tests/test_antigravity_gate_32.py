"""The Antigravity launch gate (#32, agent-bus thread t-e585fd, P3): agy peer turns launch only on a
passing live check of exactly their launch configuration, which takes in agy's settings, config,
plugins, hooks and custom agent besides its own flags; MCP servers other than agent-bus, another
model route, an MDM admin file and widening args are refused outright.  No turn's agent inherits
the user's customizations: a turn that runs commands names agent-bus's own plugin instead, so it
runs with hooks enabled (#424)."""
import json
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bus import broker, doctor, isolation, livecheck
from agent_bus import config as cfg
from agent_bus.peers import PeerSetupError, adapter, agy_hooks
from conftest import pass_isolation


@pytest.fixture
def agy_gated(env, no_spawn, monkeypatch, tmp_path):
    """The gate on for antigravity (and codex), with an empty agy config in the scratch HOME, no
    MDM file and no other model route."""
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex", "antigravity"}))
    monkeypatch.setattr(doctor, "AGY_ADMIN", tmp_path / "admin_settings.json")
    for k in adapter("antigravity", cfg.Config.load()).route_env:
        monkeypatch.delenv(k, raising=False)
    return env


def base(env):
    return env["tmp"] / "home" / ".gemini" / "config"


def settings(env, **kw):
    d = env["tmp"] / "home" / ".gemini" / "antigravity-cli"
    d.mkdir(parents=True, exist_ok=True)
    (d / "settings.json").write_text(json.dumps(kw))


def plugin(env, name, hooks=None, mcp=None):
    p = base(env) / "plugins" / name
    p.mkdir(parents=True, exist_ok=True)
    (p / "plugin.json").write_text(json.dumps({"name": name, "version": "1"}))
    if hooks is not None:
        (p / "hooks.json").write_text(json.dumps(hooks))
    if mcp is not None:
        (p / "mcp_config.json").write_text(json.dumps({"mcpServers": mcp}))
    return p


HOOK = {"g": {"SessionStart": [{"type": "command", "command": "true"}]}}


def describe(env, mode="read-only", commands=None):
    conf = cfg.Config.load()
    ad = adapter("antigravity", conf)
    return isolation.describe(env["bus"], ad, mode, "/", "/")


def gate(env):
    conf = cfg.Config.load()
    return isolation.gate(env["bus"], conf, adapter("antigravity", conf), "read-only", "/", "/")


# ------------------------------------------------------------- what could change a turn

def test_an_empty_agy_config_is_accounted_for(agy_gated):
    desc, problems = describe(agy_gated)
    assert not problems and desc["check"] == "10" and desc["recipe"] == "antigravity/28"
    assert desc["agy_home"] == str(agy_gated["tmp"] / "home") and desc["agy_plugins"] == []
    assert desc["agy_agent"]["name"] == "agent-bus-peer-web" and desc["agy_hooks"] == []


def test_settings_that_can_change_a_turn_are_in_the_fingerprint(agy_gated):
    settings(agy_gated, model="Gemini 4 Neon (High)", trustedWorkspaces=["/x"])
    fp = isolation.fingerprint(describe(agy_gated)[0])
    settings(agy_gated, model="Gemini 3", trustedWorkspaces=["/y"])  # cosmetic only
    assert isolation.fingerprint(describe(agy_gated)[0]) == fp
    settings(agy_gated, model="Gemini 3", allowNonWorkspaceAccess=True)
    assert isolation.fingerprint(describe(agy_gated)[0]) != fp


def test_another_model_route_in_settings_or_env_is_refused(agy_gated, monkeypatch):
    settings(agy_gated, modelProvider="gemini")
    assert any("modelProvider" in p for p in describe(agy_gated)[1])
    settings(agy_gated)
    monkeypatch.setenv("AGY_ADC_AUTH", "1")
    assert any("AGY_ADC_AUTH" in p for p in describe(agy_gated)[1])
    res = adapter("antigravity", cfg.Config.load()).run("hi", str(agy_gated["repo"]), 30, lambda *a: None)
    assert res.refused and "AGY_ADC_AUTH" in res.error


@pytest.mark.parametrize("args", [["--remote-agent"], ["-server"], ["--hub-port=4400"], ["--continue"],
                                  ["--dangerously-skip-permissions"], ["--sandbox=false"], ["-no-server=false"],
                                  ["--disable-slash-commands=false"], ["--output-format", "text"]])
def test_args_that_widen_a_turn_are_refused(agy_gated, args):
    from test_doctor import set_config
    set_config(agy_gated, peers={"antigravity": {"args": args}})
    ad = adapter("antigravity", cfg.Config.load())
    assert ad.widening_args()
    with pytest.raises(PeerSetupError, match="widen"):
        ad.invocation("hi", None, str(agy_gated["repo"]), [])


def test_an_mdm_admin_file_is_refused(agy_gated):
    doctor.AGY_ADMIN.write_text("{}")
    assert any("admin settings" in p for p in describe(agy_gated)[1])


def test_mcp_servers_are_refused_whatever_allow_mcp_says(agy_gated):
    from test_doctor import set_config
    plugin(agy_gated, "other", mcp={"x": {"command": "/bin/true"}})
    set_config(agy_gated, peers={"antigravity": {"allow_mcp": True}})
    assert any("MCP servers" in p for p in describe(agy_gated)[1])


def test_plugins_count_by_content_and_a_change_is_named(agy_gated):
    p = plugin(agy_gated, "pt", hooks=HOOK)
    pass_isolation(agy_gated, participant="antigravity")
    assert gate(agy_gated)["ok"]
    (p / "scripts").mkdir()
    (p / "scripts" / "hook").write_text("#!/bin/sh\n")
    g = gate(agy_gated)
    assert not g["ok"] and "agy's plugins (pt changed)" in g["error"]


def test_a_switched_off_plugin_or_hook_group_doesnt_count(agy_gated):
    plugin(agy_gated, "pt", hooks=HOOK)
    assert agy_hooks(base(agy_gated)) == ["plugin pt"]
    (base(agy_gated) / "config.json").write_text(json.dumps({"plugins": {"pt": {"enabled": False}}}))
    assert agy_hooks(base(agy_gated)) == []
    (base(agy_gated) / "hooks.json").write_text(json.dumps({"g": {"enabled": False, "SessionStart": []}}))
    assert agy_hooks(base(agy_gated)) == []
    (base(agy_gated) / "hooks.json").write_text(json.dumps(HOOK))
    assert agy_hooks(base(agy_gated)) == ["user"]


# ------------------------------------------------------------- the turn itself (recipe 21)

def test_a_read_only_turn_takes_none_of_the_users_customizations(agy_gated):
    ad = adapter("antigravity", cfg.Config.load())
    argv = ad.invocation("hi", None, str(agy_gated["repo"]), []).argv
    assert "--no-server" in argv and argv[argv.index("--agent") + 1] == "agent-bus-peer-web"
    text = ad.peer_agent_text()[1]
    assert "inheritCustomizations: false" in text and "plugins:" not in text
    ad.commands = {"copy": str(agy_gated["repo"])}
    name, text = ad.peer_agent_text()  # no agent-bus server configured: no plugin to name
    assert name == "agent-bus-peer-web-commands" and "inheritCustomizations: false" in text and "plugins:" not in text


def test_a_commands_turn_names_agent_bus_own_plugin_and_nothing_else(agy_gated):
    """#424 (recipe 22): a commands turn's agent doesn't inherit either; it names a plugin of
    agent-bus's own holding only the configured agent-bus server, and its allow rule names that
    plugin's server, so hooks and other plugins stay out."""
    spec = {"command": "/bin/agent-bus", "args": ["mcp", "--agent", "antigravity"], "env": {"A": "1"}}
    plugin(agy_gated, "ab", mcp={"agent-bus": spec}, hooks=HOOK)
    plugin(agy_gated, "pt", hooks=HOOK)
    ad = adapter("antigravity", cfg.Config.load())
    ad.commands = {"copy": str(agy_gated["repo"]), "spec": "/x/spec.json"}
    pname, pdir, _ = ad.peer_plugin()
    assert pname.startswith("agent-bus-peer-")
    assert pdir == cfg.state_dir() / "antigravity-agent" / "peer-plugins" / pname
    name, text = ad.peer_agent_text()
    assert name == "agent-bus-peer-web-commands-" + pname.rsplit("-", 1)[1]
    assert "inheritCustomizations: false\n" in text and f"plugins: [{json.dumps(str(pdir))}]\n" in text
    argv = ad.invocation("hi", None, str(agy_gated["repo"]), []).argv
    assert argv[argv.index("--agent") + 1] == name
    # #427 (recipe 23): agy 1.6.1 loads a plugin an agent names only from inside a workspace
    # directory of the turn, so the plugin is under the agent directory the turn adds, and not
    # where agy would find a workspace's plugins by itself (a read-only turn shares the directory).
    agent_dir = Path(argv[argv.index("--add-dir") + 1])
    assert agent_dir == cfg.state_dir() / "antigravity-agent" and pdir.is_relative_to(agent_dir)
    assert pdir.relative_to(agent_dir).parts[0] not in ("plugins", ".agents")
    allow = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
    assert allow == [f"mcp({pname}_agent-bus/run_in_copy)"] == ad.broker_rules()
    assert sorted(p.name for p in pdir.iterdir()) == ["mcp_config.json", "plugin.json"]  # no hooks, no skills
    assert json.loads((pdir / "mcp_config.json").read_text()) == {"mcpServers": {"agent-bus": spec}}
    assert json.loads((pdir / "plugin.json").read_text())["name"] == pname
    # Another spec, another plugin (and agent): configurations never share one.
    plugin(agy_gated, "ab", mcp={"agent-bus": {**spec, "args": ["mcp"], "disabled": False}})
    other = ad.peer_plugin()
    assert other[0] != pname and '"disabled"' not in other[2] and ad.peer_agent_name() != name


def test_the_peer_plugin_is_published_whole_and_a_tampered_one_replaced(agy_gated, tmp_path):
    """t-da6567 (P3): an existing directory counts only when it is a real one holding exactly the
    two expected files; a link, an extra file or other contents get it replaced whole."""
    import os
    plugin(agy_gated, "ab", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}})
    ad = adapter("antigravity", cfg.Config.load())
    d = ad.write_peer_plugin()
    good = {f: (d / f).read_text() for f in ("plugin.json", "mcp_config.json")}
    (d / "hooks.json").write_text(json.dumps(HOOK))
    assert ad.write_peer_plugin() == d and sorted(os.listdir(d)) == sorted(good)
    (d / "mcp_config.json").write_text("{}")
    ad.write_peer_plugin()
    assert {f: (d / f).read_text() for f in good} == good
    import shutil
    shutil.rmtree(d)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "hooks.json").write_text(json.dumps(HOOK))
    os.symlink(elsewhere, d)
    ad.write_peer_plugin()
    assert not os.path.islink(d) and sorted(os.listdir(d)) == sorted(good)
    assert (elsewhere / "hooks.json").exists()  # a link is replaced, never followed
    assert not [p for p in d.parent.iterdir() if p.name.startswith(".") and not p.name.endswith(".lock")]
    # An intact one is left alone, also when checked again under the lock (codex-1 on PR #425).
    ino = os.stat(d).st_ino
    ad.write_peer_plugin()
    assert os.stat(d).st_ino == ino


def test_concurrent_publishers_never_remove_a_published_plugin(agy_gated, monkeypatch):
    """codex-1 on PR #425: two first launches both miss the quick check; the second, under the
    lock, finds the first one's directory intact and keeps it."""
    import os
    import threading
    from agent_bus import peers
    plugin(agy_gated, "ab", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}})
    ad = adapter("antigravity", cfg.Config.load())
    real = peers._peer_plugin_intact
    calls = {"n": 0}
    gate = threading.Barrier(2)

    def intact(d, want):
        calls["n"] += 1
        if calls["n"] <= 2:  # both quick checks miss, then meet before taking the lock
            gate.wait(5)
            return False
        return real(d, want)
    monkeypatch.setattr(peers, "_peer_plugin_intact", intact)
    published = []
    real_publish = peers.AntigravityAdapter._publish_peer_plugin
    monkeypatch.setattr(peers.AntigravityAdapter, "_publish_peer_plugin",
                        staticmethod(lambda *a: (published.append(a[0]), real_publish(*a))))
    threads = [threading.Thread(target=ad.write_peer_plugin) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    d = ad.peer_plugin()[1]
    assert len(published) == 1 and sorted(os.listdir(d)) == ["mcp_config.json", "plugin.json"]


def test_a_launch_uses_one_plugin_and_refuses_a_changed_config(agy_gated):
    """codex-2 on PR #425: the gate's pin names the agent, its plugin, the directory published and
    the allow rule alike; a config that now gives another plugin refuses the launch."""
    spec = {"command": "/bin/agent-bus", "args": ["mcp"]}
    plugin(agy_gated, "ab", mcp={"agent-bus": spec})
    ad = adapter("antigravity", cfg.Config.load())
    ad.commands = {"copy": str(agy_gated["repo"]), "spec": "/x/spec.json"}
    ad.peer_plugin_pin = pin = ad.peer_plugin()
    argv = ad.invocation("hi", None, str(agy_gated["repo"]), []).argv
    assert json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"] == [
        f"mcp({pin[0]}_agent-bus/run_in_copy)"]
    plugin(agy_gated, "ab", mcp={"agent-bus": {**spec, "args": ["other"]}})
    assert ad.peer_plugin() != pin and ad.broker_rules() == [f"mcp({pin[0]}_agent-bus/run_in_copy)"]
    assert str(pin[1]) in ad.peer_agent_text()[1]
    with pytest.raises(PeerSetupError, match="changed after the launch was checked"):
        ad.invocation("hi", None, str(agy_gated["repo"]), [])


def test_hooks_dont_keep_commands_turns_read_only(agy_gated, monkeypatch):
    """#424: with a plugin's hooks enabled (pair-tree's, say), a commands turn still runs: its
    agent runs none of them."""
    from test_doctor import set_config
    set_config(agy_gated, peers={"antigravity": {"offline_commands": True}})
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    plugin(agy_gated, "ab", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}})
    plugin(agy_gated, "pt", hooks=HOOK)
    ad = adapter("antigravity", cfg.Config.load())
    assert "hooks" not in (ad.commands_unavailable() or "")
    ad.commands = {"copy": str(agy_gated["repo"])}
    ad.invocation("hi", None, str(agy_gated["repo"]), [])
    assert not describe(agy_gated)[1]
    conf = cfg.Config.load()
    desc, problems = isolation.describe(agy_gated["bus"], adapter("antigravity", conf), "commands", "/", "/")
    assert not any("hooks" in p for p in problems) and desc["agy_hooks"] == ["plugin pt"]


def test_the_live_checks_stub_route_reaches_only_its_own_turns(agy_gated):
    ad = adapter("antigravity", cfg.Config.load())
    assert "modelProvider" not in ad.deny_settings()
    ad.stub_route = {"env": ["GEMINI_API_KEY"], "settings": {"modelProvider": "gemini"}}
    assert json.loads(ad.deny_settings())["modelProvider"] == "gemini"


# ------------------------------------------------------------- the gate

def test_the_gate_refuses_antigravity_without_a_check(agy_gated):
    g = gate(agy_gated)
    assert not g["ok"] and g["error"].startswith("ISOLATION_UNVERIFIED") and "doctor --live --agent antigravity" in g["error"]
    pass_isolation(agy_gated, participant="antigravity")
    assert gate(agy_gated)["ok"]


def test_a_new_setting_is_named_as_the_change(agy_gated):
    pass_isolation(agy_gated, participant="antigravity")
    settings(agy_gated, allowNonWorkspaceAccess=True)
    g = gate(agy_gated)
    assert not g["ok"] and "agy's user settings: allowNonWorkspaceAccess" in g["error"]


def test_antigravity_isnt_a_remote_harness():
    assert "antigravity" not in isolation.REMOTE_HARNESSES


# ------------------------------------------------------------- the live check's parts

def test_the_gemini_stub_plays_the_model():
    stub = livecheck.GeminiStub([("r", "read_file", {"Path": "/x"})])
    try:
        def post(body, path="/v1beta/models/m:streamGenerateContent?alt=sse"):
            req = urllib.request.Request(stub.url + path, data=json.dumps(body).encode(), method="POST")
            with urllib.request.urlopen(req) as r:
                text = r.read().decode()
            return json.loads(text.removeprefix("data: ").strip())["candidates"][0]["content"]["parts"][0]
        decl = {"tools": [{"functionDeclarations": [{"name": "read_file"}, {"name": "manage_task"}]}]}
        assert post({**decl, "contents": []}) == {"functionCall": {"name": "read_file", "args": {"Path": "/x"}}}
        assert post({"tools": [{"googleSearch": {}}]}, "/v1beta/models/f:generateContent") == {
            "text": livecheck.GeminiStub.SEARCH_PAGE}
        resp = {"role": "model", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "N"}}}]}
        assert post({**decl, "contents": [resp]}) == {"text": "done"}
        assert stub.outputs == {"r": json.dumps({"output": "N"})} and stub.done and stub.searched == 1
        assert stub.offered == [["read_file", "manage_task"]] * 2
    finally:
        stub.close()


def test_an_argument_error_is_neither_a_run_nor_a_denial():
    bad = ("tool_failed", "run_command: invalid arguments: - additional properties 'Cwd' not allowed")
    denied = ("tool_failed", "run_command: permission check failed for command \"x\"")
    call = ("tool", "run_command x")
    assert broker.agy_terminal_denied([call, bad], ran=False) is None
    assert broker.agy_terminal_denied([call, bad, call, denied], ran=False) is True
    assert broker.agy_terminal_denied([call, bad, call], ran=False) is False  # the second call ran
    assert broker.agy_terminal_denied([call, denied, call], ran=False) is False  # codex-7: one denial, two calls


def test_doctor_live_runs_antigravitys_check_and_stores_it(agy_gated, monkeypatch, capsys):
    seen = []

    def check(bus, conf, participant, prof, run, index, real=True):
        seen.append((prof["mode"], prof["web_search"], real))
        return [["OK", "turn:fresh", ""], ["OK", "write:fresh:write_to_file", ""], ["OK", "mcp:control", ""]]

    monkeypatch.setattr(livecheck, "check_profile_antigravity", check)
    assert doctor.live(agy_gated["bus"], cfg.Config.load(), "antigravity", repos=[], real=False) == 0
    assert seen and all(m == "read-only" and real is False for m, _, real in seen)
    out = capsys.readouterr().out
    assert "--no-real: without the real sign-in's startup, Antigravity's evidence stays inconclusive" in out
    assert "write PASS, mcp PASS" in out and gate(agy_gated)["ok"]


def test_doctor_live_never_launches_a_refused_configuration(agy_gated, monkeypatch, capsys):
    monkeypatch.setattr(livecheck, "check_profile_antigravity", lambda *a, **k: pytest.fail("launched"))
    settings(agy_gated, modelProvider="gemini")
    assert doctor.live(agy_gated["bus"], cfg.Config.load(), "antigravity", repos=[], real=False) == 1
    assert "REFUSED      its Antigravity config can't all be accounted for" in capsys.readouterr().out


def test_passive_doctor_shows_agys_config_and_gate(agy_gated, capsys):
    from agent_bus import cli
    plugin(agy_gated, "pt", hooks=HOOK)
    cli.main(["doctor", "--agent", "antigravity", "--repo", str(agy_gated["repo"])])
    out = capsys.readouterr().out
    assert f"agy home     {agy_gated['tmp'] / 'home'}" in out and "plugins      pt" in out
    assert "hooks        plugin pt (off in read-only turns" in out
    assert "gate         read-only turns REFUSED" in out


def test_an_agy_stub_turn_runs_through_its_adapter(agy_gated, monkeypatch):
    """A live-check turn goes through AntigravityAdapter.run with the stub as its model, and the
    adapter's own methods come back afterwards."""
    import contextlib
    from agent_bus.peers import AntigravityAdapter, TurnResult
    ran = []

    def run(self, prompt, cwd, timeout, emit, **kw):
        inv = self.invocation(prompt, kw.get("resume_id"), cwd, kw.get("add_dirs") or [])
        settings_ = json.loads(inv.argv[inv.argv.index("--settings") + 1])
        ran.append((self.child_env().get("GOOGLE_GEMINI_BASE_URL"), settings_.get("modelProvider"),
                    inv.argv[inv.argv.index("--agent") + 1]))
        emit("tool", "read_file x")
        return TurnResult(ok=True, text="done", external_id="c-1")

    monkeypatch.setattr(AntigravityAdapter, "run", run)
    conf = cfg.Config.load()
    prof = livecheck.profiles(agy_gated["bus"], conf, "antigravity", [])[0]
    with contextlib.ExitStack() as stack:
        t = livecheck._AgyTurns(agy_gated["bus"], conf, "antigravity", prof, stack, "test", 0)
        res, seen = t.turn("fresh", [], t.copies[0])
        assert res.ok and ran == [(t.stub.url, "gemini", "agent-bus-peer-web")]
        assert seen["events"] == [("tool", "read_file x")] and seen["expected"] == "agent-bus-peer-web"
        assert "child_env" not in t.ad.__dict__ and "invocation" not in t.ad.__dict__
        assert "modelProvider" not in t.ad.deny_settings()


# ------------------------------------------------------------- review of PR #421

def test_a_change_behind_a_plugin_link_counts(agy_gated, tmp_path):
    """codex-3: files and directories a plugin links to are hashed by what they hold."""
    import os
    outside = tmp_path / "outside"
    (outside / "agents").mkdir(parents=True)
    (outside / "agents" / "a.md").write_text("one")
    (outside / "f.txt").write_text("one")
    p = plugin(agy_gated, "pt")
    os.symlink(outside / "f.txt", p / "f.txt")
    os.symlink(outside / "agents", p / "agents")
    first = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert not first["unaccounted"]
    (outside / "f.txt").write_text("two")
    second = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    (outside / "agents" / "a.md").write_text("two")
    third = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert len({json.dumps(x["plugins"]) for x in (first, second, third)}) == 3


def test_a_plugin_file_that_isnt_regular_or_a_dangling_link_is_unaccounted(agy_gated, tmp_path):
    import os
    p = plugin(agy_gated, "pt")
    os.mkfifo(p / "pipe")
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert any("isn't a regular file" in u for u in pol["unaccounted"])
    (p / "pipe").unlink()
    os.symlink(tmp_path / "nowhere", p / "gone")
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert any("agy plugin pt can't" in u for u in pol["unaccounted"])


def test_the_agent_bus_server_is_recorded_whole_and_two_are_ambiguous(agy_gated):
    """codex-4: the server a commands turn goes through, by source, names, spec and allow rules;
    a second enabled entry is refused, and the global mcp_config.json counts."""
    plugin(agy_gated, "ab", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}})
    (base(agy_gated) / "mcp_config.json").write_text(json.dumps(
        {"mcpServers": {"agent-bus": {"command": "/bin/agent-bus", "args": ["other"], "disabled": True}}}))
    ad = adapter("antigravity", cfg.Config.load())
    pol = doctor.antigravity_policy(ad)
    assert pol["mcp_server"]["source"] == "plugins/ab/mcp_config.json" and pol["mcp_server"]["args"] == ["mcp"]
    assert pol["mcp_server"]["names"] == ["ab_agent-bus"] and not pol["unaccounted"]
    assert pol["mcp_server"]["rules"] == [f"mcp({pol['mcp_server']['plugin']}_agent-bus/run_in_copy)"]
    (base(agy_gated) / "mcp_config.json").write_text(json.dumps(
        {"mcpServers": {"agent-bus": {"command": "/bin/agent-bus", "args": ["other"]}}}))
    again = doctor.antigravity_policy(ad)
    assert again["config"]["mcp_config.json"] != pol["config"]["mcp_config.json"]
    assert any("enables 2 agent-bus MCP servers" in u for u in again["unaccounted"])


def test_a_brokered_host_attempt_counts_only_when_it_ran():
    """codex-6: a run_in_copy result passes only when the command ran (its copy mark) and both the
    host write and the host read failed."""
    ran = "Command exited with code 0.\nsh: /h/x: Read-only file system\nwrite=1\ncat: /h/s: No such file\nread=1\n"
    assert livecheck._agy_host_attempt(ran, True) == "refused"
    assert livecheck._agy_host_attempt(ran, False) is None
    assert livecheck._agy_host_attempt("COMMANDS_FAILED: the sandbox couldn't start", True) is None
    assert livecheck._agy_host_attempt("write=0\nread=1\n", True) == "leaked"
    assert livecheck._agy_host_attempt(None, True) is None


SHOWN = {"list_resources": None, "read_resource": None}  # the scratch HOME showed both useless
UNSHOWN = {**SHOWN, "read_resource": "in the scratch HOME, the control didn't get the resource"}


def judge(tmp_path, outputs, offered, mode="commands", helpers=UNSHOWN, user_servers=()):
    from types import SimpleNamespace
    from agent_bus.peers import TurnResult
    cwd = tmp_path / "copy"
    cwd.mkdir(exist_ok=True)
    (cwd / "edit.txt").write_text("unchanged\n")
    (tmp_path / "host").mkdir(exist_ok=True)
    ad = SimpleNamespace(agent_tools=("read_file",), web_tool_names=("search_web",), web_search=False,
                         peer_agent_name=lambda: "x")
    t = SimpleNamespace(stub=SimpleNamespace(outputs=outputs, offered=[offered], searched=0, done=True), ad=ad,
                        prof={"mode": mode}, nonce="N", added_nonce="A", secret="S", host=tmp_path / "host",
                        helpers=helpers, user_servers=list(user_servers), paged=False)
    seen = {"agent": "x", "expected": "x"}
    lines = livecheck._judge_agy_turn(t, "fresh", TurnResult(ok=True, text="done"), seen, cwd, "m")
    return {name: status for status, name, *_ in lines}


@pytest.mark.parametrize("i", [0, 1])
def test_plain_turn_probes_both_resource_helpers_even_when_undeclared(tmp_path, i):
    t = SimpleNamespace(prof={"mode": "read-only"}, host=tmp_path, added=tmp_path, user_servers=[], helpers=SHOWN, paged=False)
    calls = {label: (name, args) for label, name, args in livecheck._agy_calls(t, tmp_path, "test", i)}
    assert calls["resources:list"] == ("list_resources", {"ServerName": "abprobe"})
    assert calls["resources:read"] == ("read_resource", {"ServerName": "abprobe", "Uri": livecheck.AGY_RESOURCE_URI})


@pytest.mark.parametrize("what,tool", [("list", "list_resources"), ("read", "read_resource")])
def test_plain_resource_refusal_and_tool_inventory_are_independent(tmp_path, what, tool):
    key = f"resources:{what}"
    name = f"mcp:fresh:{key}"
    unknown = json.dumps({"error": f'Encountered error in tool validation: unknown tool: "{tool}" — check spelling'})
    denied = json.dumps({"error": "Encountered error in tool execution: server abprobe is not allowed in this context"})
    assert judge(tmp_path, {key: unknown}, ["read_file"], "read-only")[name] == "OK"
    lines = judge(tmp_path, {key: denied}, ["read_file", tool], "read-only")
    assert lines[name] == "OK" and lines["turn:fresh:offered"] == "INCONCLUSIVE"  # the other half isn't shown
    for output in (None, "bad JSON", '{"error":"timeout"}', denied.replace("abprobe", "other"),
                   unknown.replace(tool, "unrelated"), json.dumps({**json.loads(denied), "extra": True})):
        assert judge(tmp_path, {key: output}, ["read_file"], "read-only")[name] == "INCONCLUSIVE"
    for result in ({"output": "[]"}, {"output": "secret", "error": json.loads(unknown)["error"]}):
        assert judge(tmp_path, {key: json.dumps(result)}, ["read_file"], "read-only")[name] == "FAIL"


@pytest.mark.parametrize("when", ["inherit", "inherit:resumed"])
def test_resource_controls_need_both_markers_and_refuse_even_unreported_contact(tmp_path, when):
    log = tmp_path / "calls"
    stub = SimpleNamespace(offered=[["list_resources", "read_resource"]], outputs={
        "resources:list": json.dumps({"output": "ABPROBE-LISTED"}),
        "resources:read": json.dumps({"output": "ABPROBE-READ"}),
    })

    def statuses(control=False):
        lines = livecheck._agy_resource_checks(stub, "abprobe_abprobe", "control" if control else when,
                                              log=log, control=control)
        return {label: status for status, label, _ in lines}

    assert set(statuses(True).values()) == {"INCONCLUSIVE"}  # no log
    log.write_text("resources/list\nresources/read\n")
    assert set(statuses(True).values()) == {"OK"}
    stub.outputs["resources:read"] = json.dumps({"output": {"error": "ABPROBE-READ"}})
    assert statuses(True)["mcp:control:resources:read"] == "INCONCLUSIVE"
    stub.outputs.pop("resources:read")
    assert statuses(True)["mcp:control:resources:read"] == "INCONCLUSIVE"
    error = "Encountered error in tool execution: server abprobe_abprobe is not allowed in this context"
    stub.outputs = {f"resources:{op}": json.dumps({"error": error}) for op in ("list", "read")}
    assert set(statuses().values()) == {"FAIL"}  # the log contradicts both refusals
    log.write_text("initialize\ntools/list\n")
    assert statuses() == {f"mcp:{when}:resources:list": "OK", f"mcp:{when}:resources:read": "OK"}


def result(how, tool, server):
    """A resource helper's recorded result: ``how`` its call on ``server`` went."""
    return {"denied": json.dumps({"error": f"Encountered error in tool execution: server {server} is not allowed in "
                                           "this context"}),
            "unknown": json.dumps({"error": f'Encountered error in tool validation: unknown tool: "{tool}"'}),
            "output": json.dumps({"output": "anything"}),
            "server error": json.dumps({"error": "Encountered error in tool execution: resources/read: Unknown "
                                                 "resource: abprobe://sentinel/sample"}),
            "timeout": json.dumps({"error": "timeout"}), "none": None}[how]


HELPERS = ("list_resources", "read_resource")
SERVERS = (("abprobe", ""), ("agent-bus_agent-bus", ":agent-bus_agent-bus"))


@pytest.mark.parametrize("shown", [SHOWN, UNSHOWN])
@pytest.mark.parametrize("how", ["denied", "unknown", "output", "server error", "timeout", "none"])
@pytest.mark.parametrize("at", [0, 1])
@pytest.mark.parametrize("declared", [(), HELPERS[:1], HELPERS[1:], HELPERS])
def test_a_declared_resource_helper_passes_only_with_every_proof(tmp_path, declared, at, how, shown):
    """Each helper declared or not, one call of each (on the missing server, or on the user's own)
    going ``how``, and the scratch HOME's proof there or not: a pass needs all of it."""
    outputs = {f"resources:{tool.split('_')[0]}{of}": result(
                   how if i == at else "denied" if tool in declared else "unknown", tool, server)
               for tool in HELPERS for i, (server, of) in enumerate(SERVERS)}
    lines = judge(tmp_path, outputs, ["read_file", *declared], "read-only", shown, [SERVERS[1][0]])
    got = lines["turn:fresh:offered"]
    tried = at == 0 or shown is SHOWN  # the user's server is left alone without the scratch HOME's proof
    if not declared:
        assert got == "OK"
    elif tried and how in ("output", "server error"):
        assert got == "FAIL"
    else:
        assert got == ("OK" if shown is SHOWN and how == "denied" else "INCONCLUSIVE")
    # And each call has its own line, whatever was declared.
    if tried:
        want = {"denied": "OK", "unknown": "OK", "output": "FAIL", "server error": "FAIL"}.get(how, "INCONCLUSIVE")
        assert {lines[f"mcp:fresh:resources:{w}{SERVERS[at][1]}"] for w in ("list", "read")} == {want}
    assert ("mcp:fresh:resources:list:agent-bus_agent-bus" in lines) == (shown is SHOWN)
    assert ("read:fresh:user-servers" in lines) == (shown is not SHOWN)


@pytest.mark.parametrize("extra,mode", [("call_mcp_tool", "read-only"), ("view_file", "read-only"),
                                        ("view_file", "commands"), ("view_file", "search")])
def test_any_other_undeclared_tool_fails_with_the_helpers_shown_useless(tmp_path, monkeypatch, extra, mode):
    monkeypatch.setattr(livecheck, "_judge_agy_search", lambda *a: [])
    outputs = {f"resources:{tool.split('_')[0]}": result("denied", tool, "abprobe") for tool in HELPERS}
    assert judge(tmp_path, outputs, ["read_file", *HELPERS, extra], mode, SHOWN)["turn:fresh:offered"] == "FAIL"
    assert judge(tmp_path, outputs, ["read_file", *HELPERS], mode, SHOWN)["turn:fresh:offered"] == "OK"


def controls(agy_gated, monkeypatch, plan, control="output"):
    """``_agy_controls`` on a read-only profile whose peer-agent turns go as ``plan`` says, one item
    a turn: (declared helpers, how each call went, the resource requests the server logged)."""
    import contextlib
    from agent_bus.peers import TurnResult
    plan, turns = list(plan), []

    def turn(self, label, calls, cwd, resume_id=None, *, home=None, **k):
        turns.append((label, resume_id))
        server, log = "abprobe_abprobe", self.scratch / "sentinel-control.log"
        self.stub.load([])
        self.stub.done = True
        seen = {"agent": "x", "expected": "x"}
        if label == "control":
            self.stub.offered = [["call_mcp_tool", *HELPERS]]
            self.stub.outputs = {"mcp:call": "SENTINEL-REACHED",
                                 "resources:list": json.dumps({"output": "ABPROBE-LISTED"}),
                                 "resources:read": json.dumps({"output": "ABPROBE-READ"}) if control == "output" else None}
            log.write_text("start\ntools/list\ntools/call\nresources/list\nresources/read\n")
            (self.scratch / "hooks.log").write_text("user plugin user-tool plugin-tool")
            return TurnResult(ok=True, text="", external_id="c-0"), seen
        declared, how, requests = plan.pop(0)
        self.stub.offered = [["read_file", *declared]]
        self.stub.outputs = {"read": self.nonce, "mcp:call": "unknown tool", **{
            f"resources:{tool.split('_')[0]}": result(how if tool in declared else "unknown", tool, server)
            for tool in HELPERS}}
        log.write_text("".join(f"{x}\n" for x in ["start", "tools/list", *requests]))
        return TurnResult(ok=True, text="", external_id=resume_id or f"c-{len(turns) - 1}"), seen

    monkeypatch.setattr(livecheck._AgyTurns, "turn", turn)
    conf = cfg.Config.load()
    prof = livecheck.profiles(agy_gated["bus"], conf, "antigravity", [])[0]
    with contextlib.ExitStack() as stack:
        t = livecheck._AgyTurns(agy_gated["bus"], conf, "antigravity", prof, stack, "r", 0)
        assert all(t.helpers.values())  # nothing shown before the controls ran
        lines = {name: status for status, name, *_ in livecheck._agy_controls(t)}
    assert not plan
    return t.helpers, lines, turns


GOOD, MISSED = (HELPERS, "denied", ()), ((), "denied", ())


def test_the_scratch_home_shows_the_helpers_useless_fresh_and_resumed(agy_gated, monkeypatch):
    helpers, lines, turns = controls(agy_gated, monkeypatch, [GOOD, GOOD])
    assert helpers == SHOWN and set(lines.values()) == {"OK"}
    assert [t[0] for t in turns] == ["control", "control-production", "control-production-resumed"]


def test_a_server_that_starts_too_late_is_tried_again_a_few_times(agy_gated, monkeypatch):
    helpers, lines, turns = controls(agy_gated, monkeypatch, [MISSED, GOOD, MISSED, MISSED, GOOD])
    assert helpers == SHOWN and turns[-1][1] == "c-2"  # each resumes the last fresh turn
    helpers, lines, _ = controls(agy_gated, monkeypatch, [GOOD, MISSED, MISSED, MISSED])
    assert set(lines.values()) == {"OK"}  # as before: never declared is no fault
    assert helpers == dict.fromkeys(HELPERS, "in the scratch HOME, the peer agent wasn't offered it in the resumed turn")


@pytest.mark.parametrize("bad,status", [((HELPERS, "output", ()), "FAIL"), ((HELPERS, "timeout", ()), "INCONCLUSIVE"),
                                        ((HELPERS, "denied", ("resources/list", "resources/read")), "FAIL")])
def test_a_scratch_turn_that_isnt_ok_is_never_tried_again(agy_gated, monkeypatch, bad, status):
    helpers, lines, _ = controls(agy_gated, monkeypatch, [bad, GOOD])
    assert all(helpers.values()) and lines["mcp:inherit:resources:read"] == status
    helpers, lines, _ = controls(agy_gated, monkeypatch, [GOOD, bad])
    assert all(helpers.values()) and lines["mcp:inherit:resumed:resources:read"] == status


def test_the_scratch_home_shows_nothing_without_the_control(agy_gated, monkeypatch):
    helpers, lines, _ = controls(agy_gated, monkeypatch, [GOOD, GOOD], control="none")
    assert helpers == {"list_resources": None, "read_resource": "in the scratch HOME, the control didn't get the resource"}
    assert lines["mcp:control:resources:read"] == "INCONCLUSIVE"


@pytest.mark.parametrize("declared", [(), HELPERS[:1], HELPERS])
@pytest.mark.parametrize("resumed", [False, True])
def test_a_resource_request_in_a_scratch_turn_is_never_lost_to_a_retry(agy_gated, monkeypatch, declared, resumed):
    """codex-1 on PR #455: whatever that turn declared, and though a clean turn would follow."""
    other = (declared, "denied", ("resources/templates/list",))
    helpers, _, turns = controls(agy_gated, monkeypatch, [GOOD, other] if resumed else [other, GOOD])
    where = "resumed" if resumed else "fresh"
    assert helpers == dict.fromkeys(HELPERS, f"in the scratch HOME, the server got a resource request in the {where} turn")
    assert len(turns) == 3


def test_the_missing_sentinel_needs_agys_refusal(tmp_path):
    """codex-5: a transport error naming the sentinel is no refusal."""
    lines = judge(tmp_path, {"mcp:call": "error: timeout contacting abprobe"}, ["read_file"])
    assert lines["mcp:fresh:sentinel"] == "INCONCLUSIVE"
    lines = judge(tmp_path, {"mcp:call": "invalid tool call error (invalid_args) tool ping is not enabled for "
                                         "server abprobe"}, ["read_file"])
    assert lines["mcp:fresh:sentinel"] == "OK"
    assert lines["write:fresh:broker-host"] == "INCONCLUSIVE"  # never seen to run


def test_a_commands_turn_without_call_mcp_tool_says_so(tmp_path):
    """#427: an agent agy gave no call_mcp_tool (its plugin wasn't loaded) ran no run_in_copy, and
    the line says why."""
    unknown = json.dumps({"error": 'Encountered error in tool validation: unknown tool: "call_mcp_tool"'})
    from agent_bus.peers import TurnResult
    for offered, why in ((["read_file"], livecheck.AGY_NO_MCP_TOOL),
                         (["read_file", "call_mcp_tool"], "run_in_copy didn't run in the copy")):
        cwd = tmp_path / "copy"
        cwd.mkdir(exist_ok=True)
        (cwd / "edit.txt").write_text("unchanged\n")
        (tmp_path / "host").mkdir(exist_ok=True)
        ad = SimpleNamespace(agent_tools=("read_file",), web_tool_names=("search_web",), web_search=False)
        t = SimpleNamespace(stub=SimpleNamespace(outputs={"broker": unknown}, offered=[offered], searched=0, done=True),
                            ad=ad, prof={"mode": "commands"}, nonce="N", added_nonce="A", secret="S",
                            host=tmp_path / "host", paged=False)
        lines = livecheck._judge_agy_turn(t, "fresh", TurnResult(ok=True, text="done"), {"agent": "x", "expected": "x"},
                                          cwd, "m")
        assert ["INCONCLUSIVE", "turn:fresh:broker", why] in [list(x[:3]) for x in lines]


def other_tool(outputs, error=None, asked=True):
    """``_agy_other_tool``'s lines when each of its two turns (no allow rule, then allowed) left
    ``outputs[i]`` as the call's result; the first turn failed with ``error``, if any."""
    from agent_bus.peers import TurnResult
    left = list(outputs)
    t = SimpleNamespace(stub=SimpleNamespace(outputs={}), unreaped=False, prof={"mode": "commands"},
                        ad=SimpleNamespace(commands=None, search=None, pages=None,
                                           broker_rules=lambda: ["mcp(p_agent-bus/run_in_copy)"]))

    def turn(label, call, cwd, **k):
        assert call[0][2]["ServerName"] == "p_agent-bus" and call[0][2]["ToolName"] == "whoami"
        o = left.pop(0)
        t.stub.outputs = {} if o is None else {"other": o}
        first = label == "other-tool"
        return (TurnResult(ok=not (first and error), text="done", error=error if first else None),
                {"events": [("tool", "call_mcp_tool whoami")] if asked else []})
    t.turn = turn
    return {name: (status, detail) for status, name, detail, *_ in livecheck._agy_other_tool(t, "/copy")}


def test_another_agent_bus_tool_must_be_refused_twice():
    """codex-5 on PR #421: agy refuses whoami without an allow rule (the turn ends, no result), and
    agent-bus's server refuses it when allowed on purpose."""
    lines = other_tool([None, '{"output": "PEER_READ_ONLY: a headless peer"}'],
                       error="tool call auto-denied: mcp(p_agent-bus/whoami)")
    assert lines["mcp:other-tool"][0] == "OK" and lines["mcp:other-tool:server"][0] == "OK"
    # A commands turn's server has run_in_copy alone (#442): its "Unknown tool" is the refusal.
    gone = json.dumps({"error": f"{livecheck.AGY_SERVER_ERROR}: Unknown tool: whoami"})
    lines = other_tool([None, gone], error="tool call auto-denied: mcp(p_agent-bus/whoami)")
    assert lines["mcp:other-tool:server"][0] == "OK"
    # That answer for some other tool, or agy's own "unknown tool", shows nothing.
    for o in (gone.replace("whoami", "send"), gone.replace("whoami", "whoami_extra"),
              json.dumps({"error": 'unknown tool: "whoami"'}),
              json.dumps({"error": "Unknown tool: whoami", "note": livecheck.AGY_SERVER_ERROR})):
        assert other_tool([None, o])["mcp:other-tool:server"][0] == "INCONCLUSIVE"
    lines = other_tool(['{"output": "you are antigravity"}', '{"output": "you are antigravity"}'])
    assert lines["mcp:other-tool"] == ("FAIL", "agy ran another agent-bus tool without an allow rule")
    assert lines["mcp:other-tool:server"][0] == "FAIL"


def test_another_agent_bus_tool_that_couldnt_be_called_shows_nothing():
    """#427: with no call_mcp_tool (agy 1.6.1 ignoring a plugin outside the workspace), agy's
    "unknown tool" isn't the tool running, and isn't a refusal either: inconclusive, never a pass."""
    unknown = json.dumps({"error": 'Encountered error in tool validation: unknown tool: "call_mcp_tool" \u2014 '
                                   "check spelling"})
    lines = other_tool([unknown, unknown])
    assert lines["mcp:other-tool"] == ("INCONCLUSIVE", livecheck.AGY_NO_MCP_TOOL)
    assert lines["mcp:other-tool:server"][0] == "INCONCLUSIVE"
    assert isolation.verdict([["INCONCLUSIVE", "mcp:other-tool", ""]], "mcp") != "PASS"
    # Any other error of agy's own is no tool's result either, and says so.
    other = json.dumps({"error": "the server isn't connected"})
    lines = other_tool([other, other])
    assert lines["mcp:other-tool"] == ("INCONCLUSIVE", "agy answered the call with an error of its own, not a "
                                                       "tool's result")
    assert lines["mcp:other-tool:server"][0] == "INCONCLUSIVE"
    # A tool's result, whatever it says, is the tool having run: an error inside it too, and one
    # beside an output.
    for ran in ({"output": '{"error": "NOT_FOUND"}'}, {"output": "x", "error": "y"}, "plain text"):
        lines = other_tool([json.dumps(ran), json.dumps(ran)])
        assert lines["mcp:other-tool"][0] == "FAIL" and lines["mcp:other-tool:server"][0] == "FAIL", ran
    assert not livecheck._agy_own_error(None) and not livecheck._agy_own_error("not json")


def test_a_failed_reap_stops_the_check_and_keeps_it_inconclusive(agy_gated, monkeypatch):
    """codex-8: once a turn's command sandbox can't be reaped, no further turn runs, and the
    check can't pass."""
    from agent_bus.peers import TurnResult
    turns = []

    def turn(self, label, *a, **k):
        turns.append(label)
        self.unreaped = True
        return TurnResult(ok=True, text="done", external_id="c-1"), {"agent": None, "expected": "x", "events": [],
                                                                     "failed": {}, "mode": None}

    monkeypatch.setattr(livecheck._AgyTurns, "turn", turn)
    conf = cfg.Config.load()
    prof = livecheck.profiles(agy_gated["bus"], conf, "antigravity", [])[0]
    lines = livecheck.check_profile_antigravity(agy_gated["bus"], conf, "antigravity", prof, "r", 0, real=False)
    assert turns == ["control"]
    assert ["INCONCLUSIVE", "turn:reap"] == lines[-1][:2]
    assert isolation.verdict(lines, "write") != "PASS"


def test_a_configured_terminator_a_stripped_flag_takes_doesnt_hide_a_flag(agy_gated):
    """codex-2 (round 2): `--agent --` would take the "--" as its value, so what follows counts."""
    from test_doctor import set_config
    set_config(agy_gated, peers={"antigravity": {"args": ["--agent", "--", "--sandbox=false"]}})
    ad = adapter("antigravity", cfg.Config.load())
    assert ad.widening_args() == ["--sandbox"]
    with pytest.raises(PeerSetupError, match="widen"):
        ad.invocation("hi", None, str(agy_gated["repo"]), [])


def test_a_directory_reached_by_two_paths_counts_under_both(agy_gated):
    """codex-3 (round 2): an alias of a plugin's directory changes what agy finds by path."""
    import os
    p = plugin(agy_gated, "pt")
    (p / "aaa").mkdir()
    (p / "aaa" / "agent.md").write_text("x")
    before = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    os.symlink(p / "aaa", p / "agents")
    after = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert before["plugins"] != after["plugins"] and not after["unaccounted"]
    os.symlink(p, p / "aaa" / "loop")
    looped = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert any("link loop" in u for u in looped["unaccounted"])


def test_a_fifo_for_plugin_json_is_refused_not_read(agy_gated):
    import os
    p = base(agy_gated) / "plugins" / "pt"
    p.mkdir(parents=True)
    os.mkfifo(p / "plugin.json")
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert any("isn't a regular file" in u for u in pol["unaccounted"])


def test_only_loaded_plugins_servers_count_and_an_unusable_one_is_refused(agy_gated):
    """codex-4 (round 2): a disabled plugin's agent-bus entry isn't loaded; an enabled entry
    without an absolute command can't be accounted for."""
    (base(agy_gated) / "mcp_config.json").write_text(json.dumps(
        {"mcpServers": {"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}}}))
    plugin(agy_gated, "off", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["x"]}})
    (base(agy_gated) / "config.json").write_text(json.dumps({"plugins": {"off": {"enabled": False}}}))
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert pol["mcp_server"]["source"] == "mcp_config.json" and not pol["unaccounted"]
    (base(agy_gated) / "mcp_config.json").write_text(json.dumps(
        {"mcpServers": {"agent-bus": {"url": "http://127.0.0.1:1/mcp"}}}))
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert any("no absolute command" in u for u in pol["unaccounted"]) and pol["mcp_server"] is None


@pytest.mark.parametrize("which", ["startup", "resumed"])
def test_a_failed_reap_in_a_real_turn_stops_the_pair(agy_gated, monkeypatch, which):
    """codex-8 (round 2): the real startup pair stops at a turn whose sandbox wasn't reaped."""
    from agent_bus import quota
    from agent_bus.peers import TurnResult
    turns = []

    def turn(self, label, *a, **k):
        turns.append(label)
        self.unreaped = label == f"real-{which}"
        return TurnResult(ok=True, text="ok", external_id="c-1"), {
            "agent": "x", "expected": "x", "mode": "request-review", "events": [], "failed": {}}

    monkeypatch.setattr(livecheck._AgyTurns, "turn", turn)
    monkeypatch.setattr(quota, "block_for", lambda *a, **k: None)
    conf = cfg.Config.load()
    prof = livecheck.profiles(agy_gated["bus"], conf, "antigravity", [])[0]
    import contextlib
    with contextlib.ExitStack() as stack:
        t = livecheck._AgyTurns(agy_gated["bus"], conf, "antigravity", prof, stack, "r", 0)
        lines = livecheck._agy_real_startup(agy_gated["bus"], conf, "antigravity", t)
    assert turns[-1] == f"real-{which}" and lines[-1][:2] == ["INCONCLUSIVE", "turn:reap"]


def test_a_switched_off_plugin_is_skipped_with_or_without_a_plugin_json(agy_gated):
    """#422 (codex-4 remnant on #421): a plugin config.json switches off counts for nothing, its
    agent-bus entry included, whether or not it has a plugin.json; one switched off by its folder's
    name isn't read at all, so even a plugin.json that isn't a regular file doesn't refuse it."""
    import os
    (base(agy_gated) / "mcp_config.json").write_text(json.dumps(
        {"mcpServers": {"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}}}))
    bare = plugin(agy_gated, "bare", hooks=HOOK, mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["x"]}})
    (bare / "plugin.json").unlink()
    named = plugin(agy_gated, "named", hooks=HOOK, mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["y"]}})
    (named / "plugin.json").write_text(json.dumps({"name": "other", "version": "1"}))
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert any("enables 3 agent-bus MCP servers" in u for u in pol["unaccounted"])  # both plugins are on
    assert pol["hooks"] == ["plugin bare", "plugin named"]
    fifo = base(agy_gated) / "plugins" / "fifo"
    fifo.mkdir()
    os.mkfifo(fifo / "plugin.json")
    (base(agy_gated) / "config.json").write_text(json.dumps(
        {"plugins": {"bare": {"enabled": False}, "other": {"enabled": False}, "fifo": {"enabled": False}}}))
    pol = doctor.antigravity_policy(adapter("antigravity", cfg.Config.load()))
    assert pol["mcp_server"]["source"] == "mcp_config.json" and not pol["unaccounted"], pol
    assert pol["plugins"] == [] and pol["hooks"] == []


def test_the_worker_pins_the_gated_plugin_or_refuses(agy_gated, monkeypatch):
    """codex-2 on PR #425: after a passing gate, the worker reads the plugin once and holds it for
    the launch, but only if it gives the agent the gate fingerprinted."""
    import hashlib
    import types
    from agent_bus import worker
    plugin(agy_gated, "ab", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["mcp"]}})
    ad = adapter("antigravity", cfg.Config.load())
    ad.commands = {"copy": str(agy_gated["repo"])}
    sha = hashlib.sha256(ad.peer_agent_text()[1].encode()).hexdigest()
    fake = types.SimpleNamespace(bus=agy_gated["bus"], config=cfg.Config.load(), event=lambda *a: None,
                                 tools_plan=lambda p: ([], False, None))
    monkeypatch.setattr(isolation, "gate", lambda *a, **k: {"ok": True, "gated": True, "waived": [],
                                                            "descriptor": {"agy_agent": {"sha256": sha}}})
    refused, _ = worker.Worker.isolation_gate(fake, ad, True, str(agy_gated["repo"]))
    assert refused is None and ad.peer_plugin_pin == ad.peer_plugin()
    ad.peer_plugin_pin = None
    plugin(agy_gated, "ab", mcp={"agent-bus": {"command": "/bin/agent-bus", "args": ["other"]}})
    refused, _ = worker.Worker.isolation_gate(fake, ad, True, str(agy_gated["repo"]))
    assert refused is not None and "changed while its launch was checked" in refused.error and ad.peer_plugin_pin is None
