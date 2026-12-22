"""#17, Claude stage (t-2c5cba): a Claude reviewer's commands run through agent-bus's own bwrap
broker, as Antigravity's do (#316): the turn loads one MCP server, agent-bus's, and may call only
its run_in_copy tool; its built-in tools stay read-only (no Bash, Edit or Write)."""
import asyncio
import json
import os
import subprocess
import sys

import pytest

from agent_bus import broker, headbuild, mcp_server, peers, prompts, snapshot
from agent_bus import config as cfg
from agent_bus.peers import adapter

from test_agy_commands_17 import LOG_ENV, grant, spec_env
from test_peer_commands import conf_data, opt_in, write_conf
from test_read_repos import calls
from test_review_rounds import git_repo
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker


def offline(env, on=True, who="claude"):
    data = conf_data(env)
    data["peers"][who]["offline_commands"] = on
    write_conf(env, data)


def run_review(env, monkeypatch, reviewers=("claude",)):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    monkeypatch.setenv("FAKE_LOG_ENV", LOG_ENV + ",ANTHROPIC_API_KEY")
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/agent.sock")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=list(reviewers))["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    return tid, {c["agent"]: c for c in calls(env)}


def flag(argv, name):
    return argv[argv.index(name) + 1]


# ------------------------------------------------------------------ config and adapter


def test_offline_commands_is_a_claude_opt_in_too(env):
    conf = cfg.Config.load()
    assert not conf.offline_commands("claude") and not conf.uses_offline_commands("claude")
    offline(env)
    conf = cfg.Config.load()
    assert conf.offline_commands("claude") and conf.uses_offline_commands("claude")
    assert conf.uses_offline_commands() and not conf.uses_offline_commands("antigravity")
    # A worker from before this stage can't load such a config: a self-hosted review needs it.
    assert "claude_commands" in headbuild.FEATURES


def test_commands_need_the_opt_in_and_the_host(env, monkeypatch):
    ad = adapter("claude", cfg.Config.load())
    assert ad.runs_commands and ad.brokered and ad.commands_in_snapshot and not ad.snapshot_cwd
    assert "offline_commands is not set" in ad.commands_unavailable()
    offline(env)
    ad = adapter("claude", cfg.Config.load())
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: "no bwrap")
    assert ad.commands_unavailable() == "no bwrap"
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    assert ad.commands_unavailable() is None


def test_a_command_turn_loads_only_agent_bus_and_allows_only_run_in_copy(env, monkeypatch):
    monkeypatch.setattr(cfg, "own_command", lambda: ["/opt/agent-bus/bin/agent-bus"])
    monkeypatch.delenv("PYTHONPATH", raising=False)
    ad = adapter("claude", cfg.Config.load())
    plain = ad.invocation("P", None, str(env["repo"]), []).argv
    tools = "Read,Grep,Glob,WebSearch,WebFetch"
    assert "--mcp-config" not in plain and flag(plain, "--allowedTools") == tools
    ad.commands = {"copy": "/w/copy", "spec": "/w/copy.cmd/spec.json", "work": "/w", "tag": "job-1"}
    argv = ad.invocation("P", None, "/w/copy", []).argv
    # The built-in tools are the read-only ones still: no Bash, Edit or Write in the session.
    assert flag(argv, "--tools") == tools and "--strict-mcp-config" in argv
    assert flag(argv, "--permission-mode") == "dontAsk"
    assert flag(argv, "--allowedTools") == tools + ",mcp__agent-bus__run_in_copy"
    servers = json.loads(flag(argv, "--mcp-config"))["mcpServers"]
    # This build's own server, told the grant and the turn's tag in its own environment.
    assert servers == {"agent-bus": {"type": "stdio", "command": "/opt/agent-bus/bin/agent-bus",
                                     "args": ["mcp", "--agent", "claude"],
                                     "env": {"AGENT_BUS_PEER": "job-1", broker.SPEC_ENV: "/w/copy.cmd/spec.json",
                                             broker.WORK_ENV: "/w"}}}
    req = ad.isolation_request()
    assert "--strict-mcp-config" in req["mcp"] and any("run_in_copy" in r for r in req["write"])
    # Web search off still removes the web tools, and the MCP tool stays.
    data = conf_data(env)
    data["peers"]["claude"]["web_search"] = False
    write_conf(env, data)
    ad = adapter("claude", cfg.Config.load())
    ad.commands = {"copy": "/w/copy", "spec": "/w/copy.cmd/spec.json"}
    argv = ad.invocation("P", None, "/w/copy", []).argv
    assert flag(argv, "--allowedTools") == "Read,Grep,Glob,mcp__agent-bus__run_in_copy"
    assert flag(argv, "--disallowedTools") == "WebSearch,WebFetch"


def test_the_server_is_this_build_never_agent_bus_bin(env, monkeypatch):
    """codex-4: a head build's worker has the installed build in AGENT_BUS_BIN; the grant's reader
    is the build that wrote it.  codex-1: a module launch can't import from the reviewed copy."""
    monkeypatch.setenv("AGENT_BUS_BIN", "/installed/bin/agent-bus")
    monkeypatch.setattr(cfg, "_LAUNCHED_FROM", None)
    assert cfg.own_command() == [sys.executable, "-P", "-m", "agent_bus"]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["/abs/src", "", "rel/src", "."]))
    ad = adapter("claude", cfg.Config.load())
    ad.commands = {"copy": "/w/copy", "spec": "/w/s.json"}
    server = json.loads(flag(ad.invocation("P", None, "/w/copy", []).argv, "--mcp-config"))["mcpServers"]["agent-bus"]
    assert server["command"] == sys.executable
    assert server["args"] == ["-P", "-m", "agent_bus", "mcp", "--agent", "claude"]
    pkg = os.path.dirname(os.path.dirname(os.path.realpath(cfg.__file__)))
    assert server["env"]["PYTHONPATH"].split(os.pathsep) == [pkg, "/abs/src"]
    exe = env["tmp"] / "agent-bus"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(cfg, "_LAUNCHED_FROM", str(exe))
    assert cfg.own_command() == [str(exe)]


def test_a_module_launch_in_a_copy_with_its_own_agent_bus_runs_the_real_one(env, monkeypatch, tmp_path):
    """codex-1 and codex-6: the server's configured launch, run as Claude Code would (in the
    reviewed copy, with no PYTHONPATH of the caller's), runs this build's package, never the
    copy's agent_bus/."""
    copy = tmp_path / "copy"
    (copy / "agent_bus").mkdir(parents=True)
    marker = tmp_path / "shadowed"
    (copy / "agent_bus" / "__init__.py").write_text("")
    (copy / "agent_bus" / "__main__.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    monkeypatch.setattr(cfg, "_LAUNCHED_FROM", None)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    ad = adapter("claude", cfg.Config.load())
    ad.commands = {"copy": str(copy), "spec": "/w/s.json"}
    server = json.loads(flag(ad.invocation("P", None, str(copy), []).argv, "--mcp-config"))["mcpServers"]["agent-bus"]
    assert server["args"][-3:] == ["mcp", "--agent", "claude"]
    argv = [server["command"], *server["args"][:-3], "self-host-info"]
    base = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}
    out = subprocess.run(argv, cwd=copy, env={**base, **server["env"]}, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert not marker.exists() and "claude_commands" in out.stdout
    # Without -P the copy's own would have run (the hole codex-1 found).
    subprocess.run([a for a in argv if a != "-P"], cwd=copy, env={**base, **server["env"]}, capture_output=True,
                   timeout=60)
    assert marker.exists()


@pytest.mark.parametrize("args", [["--mcp-config", "/x.json"], ["--mcp-config=/x.json"], ["--allowedTools", "Bash"],
                                  ["--allowed-tools=Bash"], ["--dangerously-skip-permissions"]])
def test_configured_args_that_widen_the_turn_keep_it_read_only(env, monkeypatch, args):
    """codex-2: --strict-mcp-config keeps every server a --mcp-config passes."""
    offline(env)
    data = conf_data(env)
    data["peers"]["claude"]["args"] = args
    write_conf(env, data)
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    why = adapter("claude", cfg.Config.load()).commands_unavailable()
    assert why and args[0].split("=")[0] in why


def test_model_auth_is_kept_and_bedrock_keeps_its_aws_variables(env, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(peers.ClaudeAdapter, "managed_settings", str(env["tmp"] / "no-managed.json"))
    ad = adapter("claude", cfg.Config.load())
    assert "ANTHROPIC_API_KEY" in ad.model_auth_keep() and "CLAUDE_CODE_OAUTH_TOKEN" in ad.model_auth_keep()
    monkeypatch.setenv("AWS_PROFILE", "dev")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert "AWS_PROFILE" not in ad.model_auth_keep() and not ad.cloud_providers()
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    assert {"AWS_PROFILE", "AWS_REGION"} <= set(ad.model_auth_keep())
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "0")
    assert "AWS_PROFILE" not in ad.model_auth_keep()


@pytest.mark.parametrize("where", ["user", "config_dir", "managed"])
def test_bedrock_or_vertex_on_in_claudes_settings_keeps_their_variables(env, monkeypatch, where):
    """codex-3: Claude Code also reads CLAUDE_CODE_USE_BEDROCK/VERTEX from its settings' env."""
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    managed = env["tmp"] / "managed-settings.json"
    monkeypatch.setattr(peers.ClaudeAdapter, "managed_settings", str(managed))
    settings = {"env": {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "true"}}
    if where == "user":
        path = env["tmp"] / "home" / ".claude" / "settings.json"
    elif where == "config_dir":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "cc"))
        path = env["tmp"] / "cc" / "settings.json"
    else:
        path = managed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings))
    monkeypatch.setenv("AWS_PROFILE", "dev")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "temp")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/k.json")
    monkeypatch.setenv("CLOUDSDK_CORE_PROJECT", "p")
    ad = adapter("claude", cfg.Config.load())
    assert ad.cloud_providers() == {"bedrock", "vertex"}
    assert {"AWS_PROFILE", "AWS_SESSION_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS",
            "CLOUDSDK_CORE_PROJECT"} <= set(ad.model_auth_keep())


def test_the_server_a_claude_turn_starts_has_run_in_copy(env, monkeypatch):
    copy, spec = grant()
    for k, v in spec_env(spec).items():
        monkeypatch.setenv(k, v)
    # Its one tool (#442: a peer was shown 13 it may not call), and the database stays shut.
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "Bus", lambda *a, **k: pytest.fail("the database was opened"))
        server = mcp_server.build("claude")
    assert [t.name for t in asyncio.run(server.list_tools())] == ["run_in_copy"]
    for other in ("whoami", "send", "reply", "finish_review"):
        with pytest.raises(Exception, match="Unknown tool"):
            asyncio.run(server.call_tool(other, {}))
    # Without AGENT_BUS_PEER the grant alone gives nothing.
    monkeypatch.delenv("AGENT_BUS_PEER")
    names = {t.name for t in asyncio.run(mcp_server.build("claude", bus=env["bus"]).list_tools())}
    assert "run_in_copy" not in names and "whoami" in names


# ------------------------------------------------------------------ worker


def test_an_opted_in_claude_review_runs_through_the_broker_in_its_copy(env, no_spawn, monkeypatch):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(peers.ClaudeAdapter, "commands_unavailable", lambda self: None)
    tid, by = run_review(env, monkeypatch)
    call = by["claude"]
    work = str(snapshot.work_root() / tid) + os.sep
    # The turn ran in a writable copy of the head, removed after it.
    assert call["cwd"].startswith(work) and not os.path.exists(call["cwd"])
    spec = call["env"].pop(broker.SPEC_ENV)
    assert spec == call["cwd"] + ".cmd/spec.json" and not os.path.exists(os.path.dirname(spec))
    # Scrubbed, but Claude Code's own model key stays (the commands get the broker's fixed env).
    assert call["env"] == {"GH_TOKEN": None, "SSH_AUTH_SOCK": None, "AWS_SECRET_ACCESS_KEY": None,
                           "GIT_TERMINAL_PROMPT": "0", "ANTHROPIC_API_KEY": "model-key"}
    server = json.loads(flag(call["argv"], "--mcp-config"))["mcpServers"]["agent-bus"]
    assert server["env"][broker.SPEC_ENV] == spec
    assert "mcp__agent-bus__run_in_copy" in flag(call["argv"], "--allowedTools")
    assert "Bash" not in flag(call["argv"], "--tools")
    p = call["prompt"]
    assert prompts.BROKER_COMMANDS.format(limit=broker.MAX_TIMEOUT_S, how=prompts.BROKER_HOW["claude"]) in p
    assert "mcp__agent-bus__run_in_copy" in p and "call_mcp_tool" not in p and "read_file" not in p
    assert prompts.PEER_COMMANDS_NET not in p  # no network, whatever web search says
    assert "- " + prompts.ACCESS_COMMANDS in p and call["cwd"] in p
    assert str(snapshot.root()) not in p  # the read-only snapshot is not where it reads


def test_without_the_opt_in_claude_stays_read_only_in_the_checkout(env, no_spawn, monkeypatch):
    opt_in(env)
    tid, by = run_review(env, monkeypatch)
    call = by["claude"]
    assert not call["cwd"].startswith(str(snapshot.work_root()))
    assert "--mcp-config" not in call["argv"] and call["env"]["GH_TOKEN"] == "secret"
    assert "run_in_copy" not in call["prompt"] and "- " + prompts.ACCESS_READ_ONLY in call["prompt"]


def test_an_opted_in_claude_on_a_host_without_the_sandbox_stays_read_only(env, no_spawn, monkeypatch):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: "bwrap (bubblewrap) is not on agent-bus's PATH")
    tid, by = run_review(env, monkeypatch)
    call = by["claude"]
    assert not call["cwd"].startswith(str(snapshot.work_root())) and "--mcp-config" not in call["argv"]
    assert "run_in_copy" not in call["prompt"]
    events = [e["text"] for e in env["bus"].events(tid) if e["kind"] == "commands"]
    assert any("claude stays read-only" in t and "bwrap" in t for t in events)


def test_a_repo_without_peer_commands_keeps_claude_in_the_checkout(env, no_spawn, monkeypatch):
    offline(env)
    monkeypatch.setattr(peers.ClaudeAdapter, "commands_unavailable", lambda self: None)
    _, by = run_review(env, monkeypatch)
    assert not by["claude"]["cwd"].startswith(str(snapshot.work_root())) and "--mcp-config" not in by["claude"]["argv"]


@pytest.mark.parametrize("harness", ["claude", "antigravity"])
def test_the_how_line_names_each_harness_tools(harness):
    how = prompts.BROKER_HOW[harness]
    assert "run_in_copy" in how
    assert ("read_file" in how) == (harness == "antigravity")
    assert ("Read, Grep" in how) == (harness == "claude")
