"""#17, Antigravity stage (t-ea190e): agy's own sandbox can't confine commands, so agent-bus runs
them itself (broker.py), through the run_in_copy tool of the agent-bus MCP server agy loads, in
an allowlisted bubblewrap sandbox with no network, no Unix sockets and no credentials."""
import asyncio
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_bus import broker, launcher, mcp_server, peers, prompts, snapshot
from agent_bus import config as cfg
from conftest import agy_prompt
from agent_bus.peers import adapter

from test_peer_commands import conf_data, opt_in, write_conf
from test_read_repos import calls
from test_review_rounds import git_repo
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker
from conftest import agy_reads

LOG_ENV = "GH_TOKEN,SSH_AUTH_SOCK,AWS_SECRET_ACCESS_KEY,GIT_TERMINAL_PROMPT," + broker.SPEC_ENV


def run_review(env, monkeypatch, reviewers=("antigravity",)):
    """test_peer_commands.run_review, logging the spec's variable too."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    monkeypatch.setenv("FAKE_LOG_ENV", LOG_ENV)
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/agent.sock")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=list(reviewers))["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    return tid, {c["agent"]: c for c in calls(env)}


def offline(env, on=True):
    data = conf_data(env)
    data["peers"]["antigravity"]["offline_commands"] = on
    write_conf(env, data)


def grant(tmp_ok=True, **kw):
    """A copy under the work root and its spec, as the worker writes them."""
    work = snapshot.work_root() / "t-abc123"
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    copy = os.path.realpath(work / os.urandom(4).hex())
    os.mkdir(copy, 0o700)
    Path(copy, "f.txt").write_text("hello\n")
    return copy, broker.write_spec(copy, kw.pop("tag", "tag-1"), kw.pop("deadline", time.time() + 300), **kw)


def spec_env(path, tag="tag-1"):
    return {broker.SPEC_ENV: path, "AGENT_BUS_PEER": tag}


# ------------------------------------------------------------------ config and adapter


def test_offline_commands_is_an_antigravity_opt_in(env):
    assert not cfg.Config.load().offline_commands("antigravity")
    offline(env)
    conf = cfg.Config.load()
    assert conf.offline_commands("antigravity") and conf.uses_offline_commands()
    data = conf_data(env)
    data["peers"]["antigravity"]["offline_commands"] = "yes"
    write_conf(env, data)
    with pytest.raises(ValueError, match="offline_commands must be true or false"):
        cfg.Config.load()
    data["peers"]["antigravity"]["offline_commands"] = True
    data["peers"]["codex"]["offline_commands"] = True
    write_conf(env, data)
    with pytest.raises(ValueError, match="applies only to the antigravity and claude harnesses"):
        cfg.Config.load()


def test_commands_need_the_opt_in_the_host_and_an_mcp_server_with_the_tool(env, monkeypatch):
    ad = adapter("antigravity", cfg.Config.load())
    assert ad.runs_commands and ad.brokered
    assert "offline_commands is not set" in ad.commands_unavailable()
    offline(env)
    ad = adapter("antigravity", cfg.Config.load())
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: "no bwrap")
    assert ad.commands_unavailable() == "no bwrap"
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    assert "no agent-bus server" in ad.commands_unavailable()
    # agy's config names the agent-bus server: its build must have run_in_copy.
    server = env["tmp"] / "agent-bus-server"
    server.write_text('#!/bin/sh\necho \'{"protocol": 2, "features": ["read_slots"]}\'\n')
    server.chmod(0o755)
    plugin = env["tmp"] / "home" / ".gemini" / "config" / "plugins" / "agent-bus"
    plugin.mkdir(parents=True)
    (plugin / "mcp_config.json").write_text(json.dumps(
        {"mcpServers": {"agent-bus": {"command": str(server), "args": ["mcp", "--agent", "antigravity"]}}}))
    assert "a build without run_in_copy" in ad.commands_unavailable()
    # One with run_in_copy from before #378 would pick its bwrap from its own PATH, not the
    # grant's (codex-2 on #389).
    server.write_text('#!/bin/sh\necho \'{"protocol": 2, "features": ["read_slots", "agy_commands"]}\'\n')
    os.utime(server, (time.time() + 5, time.time() + 5))  # a new mtime: asked again
    assert "picks the sandbox's bwrap from its PATH" in ad.commands_unavailable()
    server.write_text('#!/bin/sh\necho \'{"protocol": 2, "features": ["read_slots", "agy_commands", '
                      '"bwrap_lookup"]}\'\n')
    os.utime(server, (time.time() + 10, time.time() + 10))
    assert ad.commands_unavailable() is None
    assert "agy_commands" in __import__("agent_bus.headbuild", fromlist=["x"]).FEATURES


def test_a_command_turn_allows_only_run_in_copy_and_says_so(env):
    ad = adapter("antigravity", cfg.Config.load())
    inv = ad.invocation("P", None, str(env["repo"]), [])
    plain = inv.argv
    settings = json.loads(plain[plain.index("--settings") + 1])
    assert settings == {"permissions": {"deny": ["command(*)", "write_file(*)", "execute_url(*)"]}}
    assert agy_prompt(inv).startswith(prompts.AGY_HEADLESS)
    ad.commands = {"copy": str(env["repo"]), "spec": "/x/spec.json"}
    inv = ad.invocation("P", None, str(env["repo"]), [])
    argv = inv.argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    # The terminal and writes stay denied; only agent-bus's tool is allowed (a headless MCP call
    # is otherwise auto-denied).
    assert settings == {"permissions": {"deny": ["command(*)", "write_file(*)", "execute_url(*)"],
                                        "allow": ad.broker_rules()}}
    assert ad.broker_rules() == ["mcp(agent-bus-peer_agent-bus/run_in_copy)"]  # no server configured here
    assert agy_prompt(inv).startswith(prompts.AGY_HEADLESS_COMMANDS) and "--sandbox" in argv
    assert "agent-bus's run_in_copy" in prompts.AGY_HEADLESS_COMMANDS
    assert "other than run_in_copy" in prompts.AGY_HEADLESS_COMMANDS_NO_WEB
    # It can search, through the copy's shell, and no longer says it can't (#442).
    for guide in (prompts.AGY_HEADLESS_COMMANDS, prompts.AGY_HEADLESS_COMMANDS_NO_WEB):
        assert "run rg, grep or find with run_in_copy" in guide and "listing or search," not in guide
        # agy saves a result over about 10 KB to a file: keep searches under it (t-f9c201, t-bc06e7).
        assert "`| head -n 40`" in guide and "read that with read_file rather than search again" in guide
    assert "listing or search," in prompts.AGY_HEADLESS and "you have no search tool" not in prompts.USAGES
    # Every step resends the conversation, so every guide asks for few (#442).
    for guide in (prompts.AGY_HEADLESS, prompts.AGY_HEADLESS_COMMANDS, prompts.AGY_HEADLESS_SEARCH):
        assert "together in one step" in guide
    assert "{" not in prompts.AGY_HEADLESS and "run_in_copy" not in prompts.AGY_HEADLESS


def test_an_opted_in_agy_review_runs_through_the_broker(env, no_spawn, monkeypatch):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    tid, by = run_review(env, monkeypatch, reviewers=("antigravity",))
    call = by["antigravity"]
    work = str(snapshot.work_root() / tid) + os.sep
    (copy,) = agy_reads(call["argv"])
    assert copy.startswith(work) and not os.path.exists(copy)
    spec = call["env"].pop(broker.SPEC_ENV)
    assert spec == copy + ".cmd/spec.json" and not os.path.exists(os.path.dirname(spec))
    assert call["env"] == {"GH_TOKEN": None, "SSH_AUTH_SOCK": None, "AWS_SECRET_ACCESS_KEY": None,
                           "GIT_TERMINAL_PROMPT": "0"}
    p = call["prompt"]
    assert p.startswith(prompts.AGY_HEADLESS_COMMANDS)
    assert prompts.BROKER_COMMANDS.format(limit=broker.MAX_TIMEOUT_S, how=prompts.BROKER_HOW["antigravity"]) in p
    assert prompts.PEER_COMMANDS_NET not in p  # no network, whatever web search says
    assert "- " + prompts.ACCESS_COMMANDS in p


def test_without_the_opt_in_agy_stays_read_only(env, no_spawn, monkeypatch):
    opt_in(env)
    tid, by = run_review(env, monkeypatch, reviewers=("antigravity",))
    call = by["antigravity"]
    assert call["env"]["GH_TOKEN"] == "secret" and call["env"][broker.SPEC_ENV] is None
    assert call["prompt"].startswith(prompts.AGY_HEADLESS) and "run_in_copy" not in call["prompt"]


def test_a_non_command_turn_never_passes_a_spec_on(env, monkeypatch):
    monkeypatch.setenv(broker.SPEC_ENV, "/somewhere/spec.json")
    monkeypatch.setenv("FAKE_LOG_ENV", broker.SPEC_ENV)
    monkeypatch.setenv("FAKE_APPROVE", "antigravity")
    ad = adapter("antigravity", cfg.Config.load())
    ad.run("hi", str(env["repo"]), 30, lambda *a: None)
    assert calls(env)[-1]["env"] == {broker.SPEC_ENV: None}


# ------------------------------------------------------------------ the MCP tool


def tool_names(env):
    return {t.name for t in asyncio.run(mcp_server.build("antigravity", bus=env["bus"]).list_tools())}


def test_run_in_copy_exists_only_for_a_peer_with_a_grant(env, monkeypatch):
    assert "run_in_copy" not in tool_names(env)
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    assert "run_in_copy" not in tool_names(env)
    monkeypatch.setenv(broker.SPEC_ENV, "/x/spec.json")
    assert "run_in_copy" in tool_names(env)


def test_run_in_copy_refuses_a_bad_grant(env, monkeypatch):
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    monkeypatch.setenv(broker.SPEC_ENV, "/nonexistent/spec.json")
    server = mcp_server.build("antigravity", bus=env["bus"])
    out = asyncio.run(server.call_tool("run_in_copy", {"command": "true"}))
    (block,) = out.content
    refusal = json.loads(block.text)
    assert refusal["error"] == "COMMANDS_UNAVAILABLE" and "not agent-bus's" in refusal["message"]


# ------------------------------------------------------------------ the grant


def test_the_spec_sits_beside_the_copy_and_is_checked(env):
    copy, path = grant()
    assert path == copy + ".cmd/spec.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
    spec = broker.load_spec(spec_env(path))
    assert spec.copy == copy and spec.tag == "tag-1"
    with pytest.raises(broker.SpecError, match="may not run commands"):
        broker.load_spec({"AGENT_BUS_PEER": "tag-1"})
    with pytest.raises(broker.SpecError, match="only for a headless"):
        broker.load_spec({broker.SPEC_ENV: path})
    with pytest.raises(broker.SpecError, match="another turn"):
        broker.load_spec(spec_env(path, tag="tag-2"))
    with pytest.raises(broker.SpecError, match="time for commands is up"):
        broker.load_spec(spec_env(path), now=time.time() + 400)
    os.chmod(path, 0o644)
    with pytest.raises(broker.SpecError, match="not agent-bus's"):
        broker.load_spec(spec_env(path))
    os.chmod(path, 0o600)
    # Outside the work root, or through a symlink: not a grant.
    other = env["tmp"] / "elsewhere"
    other.mkdir(mode=0o700)
    shutil.copy(path, other / "spec.json")
    os.chmod(other / "spec.json", 0o600)
    with pytest.raises(broker.SpecError, match="not agent-bus's"):
        broker.load_spec(spec_env(str(other / "spec.json")))
    link = Path(copy + ".link")
    link.symlink_to(path)
    with pytest.raises(broker.SpecError, match="not agent-bus's"):
        broker.load_spec(spec_env(str(link)))
    # A copy that is gone ends the grant.
    shutil.rmtree(copy)
    with pytest.raises(broker.SpecError, match="copy is gone"):
        broker.load_spec(spec_env(path))


# ------------------------------------------------------------------ the sandbox's shape


def test_the_seccomp_filter_refuses_unix_sockets_and_io_uring():
    for arch in ("x86_64", "aarch64"):
        prog = broker.seccomp_filter(arch)
        assert len(prog) % 8 == 0
        ins = [struct.unpack("=HBBI", prog[i:i + 8]) for i in range(0, len(prog), 8)]
        ks = {k for _, _, _, k in ins}
        assert broker._SOCKET_NR[arch] in ks and broker._AUDIT_ARCH[arch] in ks and 425 in ks
        assert ins[-1] == (broker._RET_K, 0, 0, broker._RET_ALLOW)
        assert (broker._RET_K, 0, 0, broker._RET_ERRNO | broker._EACCES) in ins
        # Every jump lands inside the program.
        for n, (code, jt, jf, _) in enumerate(ins):
            if code in (broker._JEQ_K, broker._JGE_K):
                assert n + 1 + max(jt, jf) < len(ins)


def test_the_view_is_an_allowlist(env, tmp_path):
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    home = os.path.expanduser("~")
    secret = tmp_path / "creds"
    (secret / "bin").mkdir(parents=True)
    tools = tmp_path / "tools" / "bin"
    tools.mkdir(parents=True)
    argv = broker.bwrap_argv(spec, f"{tools}:{secret / 'bin'}:relative", home, [str(secret)], 7)
    pairs = list(zip(argv, argv[1:], argv[2:]))
    assert ("--ro-bind", "/", "/") not in pairs and "--unshare-all" in argv and argv[argv.index("--seccomp") + 1] == "7"
    assert ("--ro-bind", str(tools), str(tools)) in pairs  # a PATH directory
    assert not any(str(secret) in a for a in argv)  # one in a masked path is left out
    assert ("--bind", copy, copy) in pairs
    # tmpfs over $HOME and /tmp before anything is bound under them; the root read-only last.
    assert argv.index(home) < argv.index(copy) and argv.index("/tmp") < argv.index(copy)
    assert argv[argv.index("--remount-ro") + 1] == "/" and argv.index("--remount-ro") > argv.index(copy)
    etc = {a for a in argv if a.startswith("/etc/")}
    assert etc and all(os.path.basename(e) in broker.ETC_ENTRIES or e.startswith("/etc/static/") for e in etc
                       if os.path.dirname(e) == "/etc")
    for gone in ("/run", "/var", "/nix/var", "/etc/shadow", "/etc/ssh"):
        assert gone not in argv
    # A PATH entry that is a top-level host directory is never bound whole.
    argv = broker.bwrap_argv(spec, "/etc:/var:/run/user/1000/bin:/home", home, [], 7)
    assert not {"/var", "/home", "/run/user/1000/bin"} & set(argv)
    assert ("--ro-bind", "/etc", "/etc") not in list(zip(argv, argv[1:], argv[2:]))


def test_masked_paths_cover_state_slots_and_credentials(env):
    masked = broker.masked_paths(cfg.Config.load())
    assert str(cfg.state_dir()) in masked and snapshot.slot_top() in masked
    assert os.path.join(os.path.expanduser("~"), ".gemini") in masked
    assert os.path.realpath(snapshot.work_root().parent) in masked


# ------------------------------------------------------------------ live bwrap


def _bwrap_works() -> bool:
    found = shutil.which("bwrap")  # the host's own, which ``real_bwrap`` makes the system's
    if not found or broker.unavailable(None, os.path.realpath(found)):
        return False
    try:
        return subprocess.run([found, "--unshare-all", "--ro-bind", "/", "/", "true"], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def live(test):
    """A test that runs a real sandbox: with the host's bwrap, skipped where it has none that works."""
    skip = pytest.mark.skipif(not _bwrap_works(), reason="needs bwrap with user namespaces (Linux)")
    return pytest.mark.usefixtures("real_bwrap")(skip(test))


@live
def test_live_commands_see_no_credentials_and_write_only_the_copy(env, tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_planted")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "planted")
    ro = tmp_path / "slot"
    ro.mkdir()
    (ro / "lib.txt").write_text("readable\n")
    copy, path = grant(read_dirs=[str(ro)])
    spec = broker.load_spec(spec_env(path))
    db = cfg.db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_text("db")
    r = broker.run(spec, f"""
        env; echo ---
        cat f.txt; cat {ro}/lib.txt
        cat {db} 2>&1 | head -1
        echo x > {ro}/w 2>&1 || echo ro-refused
        echo x > /w 2>&1 || echo root-refused
        echo kept > ./out.txt
        ls -A ~ | head -3; ls /run 2>&1 | head -1
    """, 20)
    assert r.exit_code == 0, r.output
    env_part, rest = r.output.split("---", 1)
    assert "planted" not in env_part and "GH_TOKEN" not in env_part and "AGENT_BUS_PEER=tag-1" in env_part
    assert "hello" in rest and "readable" in rest and "ro-refused" in rest and "root-refused" in rest
    assert "No such file" in rest  # neither the database nor /run is there
    assert Path(copy, "out.txt").read_text() == "kept\n" and not (ro / "w").exists()


@live
def test_live_no_unix_socket_and_no_host_network(env, tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    path_sock = tools / "daemon.sock"  # a socket inside a directory the commands can read
    listeners = []
    s1 = socket.socket(socket.AF_UNIX)
    s1.bind(str(path_sock))
    s1.listen()
    s2 = socket.socket(socket.AF_UNIX)
    s2.bind("\0agent-bus-test-" + os.urandom(4).hex())
    s2.listen()
    s3 = socket.socket()
    s3.bind(("127.0.0.1", 0))
    s3.listen()
    dgram = tools / "log.sock"  # a datagram socket there too (codex-1, t-6daba8)
    s4 = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s4.bind(str(dgram))
    s4.settimeout(0.5)
    listeners += [s1, s2, s3, s4]
    try:
        copy, path = grant(path_dirs=[str(tools)])
        spec = broker.load_spec(spec_env(path))
        probe = (
            "import socket, sys\n"
            "for fam, addr in ((socket.AF_UNIX, sys.argv[1]), (socket.AF_UNIX, sys.argv[2]),\n"
            "                  (socket.AF_INET, ('127.0.0.1', int(sys.argv[3])))):\n"
            "    try:\n"
            "        s = socket.socket(fam); s.settimeout(3); s.connect(addr); print('CONNECTED', addr)\n"
            "    except OSError as e:\n"
            "        print('refused', e.errno)\n"
            "a, b = socket.socketpair(); print('socketpair ok')\n"
            "for t in (socket.SOCK_DGRAM | socket.SOCK_CLOEXEC, socket.SOCK_RAW):\n"
            "    try:\n"
            "        a, b = socket.socketpair(socket.AF_UNIX, t)\n"
            "        a.sendto(b'x', sys.argv[4]); print('DGRAM SENT')\n"
            "    except OSError as e:\n"
            "        print('dgram pair refused', e.errno)\n"
            "a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET); print('seqpacket ok')\n"
            "for fam in (40, 17):  # AF_VSOCK, AF_PACKET\n"
            "    try:\n"
            "        socket.socket(fam, socket.SOCK_STREAM if fam == 40 else socket.SOCK_RAW); print('FAMILY', fam)\n"
            "    except OSError as e:\n"
            "        print('family refused', fam, e.errno)\n"
            "socket.socket(socket.AF_INET6); socket.socket(socket.AF_NETLINK, socket.SOCK_RAW); print('inet ok')\n")
        Path(copy, "probe.py").write_text(probe)
        r = broker.run(spec, f"{sys.executable} probe.py {path_sock} '\\0{s2.getsockname()[1:].decode()}' "
                             f"{s3.getsockname()[1]} {dgram}", 20)
        assert "CONNECTED" not in r.output and r.output.count("\nrefused") + r.output.startswith("refused") == 3, r.output
        assert "refused 13" in r.output  # the seccomp filter's EACCES on socket(AF_UNIX)
        assert "socketpair ok" in r.output
        assert r.output.count("dgram pair refused 13") == 2 and "DGRAM SENT" not in r.output, r.output
        assert "seqpacket ok" in r.output and "inet ok" in r.output
        assert "family refused 40 13" in r.output and "family refused 17 13" in r.output
        with pytest.raises(OSError):
            s4.recv(10)  # nothing arrived
    finally:
        for s in listeners:
            s.close()


@live
def test_live_timeout_output_cap_and_reap(env):
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    start = time.time()
    r = broker.run(spec, "sleep 30", 1)
    assert r.timed_out and r.exit_code is None and time.time() - start < 15
    r = broker.run(spec, "head -c 100000 /dev/zero | tr '\\0' a", 20)
    assert r.omitted > 0 and len(r.output) < broker.OUTPUT_CAP + 200 and "left out" in r.output
    # A command whose server died with it still running: the worker's reap ends it.
    done = threading.Event()

    def long_call():
        try:
            broker.run(spec, "sleep 60", 60)
        finally:
            done.set()

    threading.Thread(target=long_call, daemon=True).start()
    deadline = time.time() + 10
    pids = Path(os.path.dirname(path), broker.PIDS_NAME)
    while time.time() < deadline and len(pids.read_text().splitlines()) < 6:  # two records a call
        time.sleep(0.05)
    assert broker.reap(path)
    assert done.wait(10) and not os.path.exists(os.path.dirname(path))


@live
def test_live_an_agy_turn_ends_its_commands_before_the_copy_goes(env, no_spawn, monkeypatch):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    # The fake agy's "MCP server" runs a command that outlives the turn; the worker's reap ends it.
    nap = f"sleep 1{os.getpid() % 1000}.{os.urandom(2).hex().translate(str.maketrans('abcdef', '123456'))}"
    monkeypatch.setenv("FAKE_BROKER_CMD", nap)
    _, by = run_review(env, monkeypatch, reviewers=("antigravity",))
    (copy,) = agy_reads(by["antigravity"]["argv"])
    assert not os.path.exists(copy) and not os.path.exists(copy + ".cmd")
    assert subprocess.run(["pgrep", "-f", nap], capture_output=True).returncode == 1  # none left


@live
def test_live_the_fake_server_runs_a_command_in_the_turns_copy(env, no_spawn, monkeypatch, tmp_path):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    out = tmp_path / "broker.json"
    monkeypatch.setenv("FAKE_BROKER_CMD", "pwd; cat one 2>/dev/null || ls")
    monkeypatch.setenv("FAKE_BROKER_OUT", str(out))
    _, by = run_review(env, monkeypatch, reviewers=("antigravity",))
    result = json.loads(out.read_text())
    assert result["exit_code"] == 0 and agy_reads(by["antigravity"]["argv"])[0] in result["output"], result


# ------------------------------------------------------------------ review t-ab913d fixes


def test_a_masked_path_inside_a_fixed_mount_is_hidden(env, tmp_path, monkeypatch):
    """codex-1: a credential store linked into a bound directory (~/.config/gh -> /nix/store/...)
    is covered again inside the sandbox."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    sysdir = tmp_path / "store"
    (sysdir / "gh-config").mkdir(parents=True)
    (sysdir / "token").write_text("x")
    monkeypatch.setattr(broker, "SYSTEM_DIRS", (str(sysdir),))
    argv = broker.bwrap_argv(spec, "", "/home/u", [str(sysdir / "gh-config"), str(sysdir / "token")], 7)
    pairs = list(zip(argv, argv[1:], argv[2:]))
    assert ("--ro-bind", str(sysdir), str(sysdir)) in pairs
    assert ("--tmpfs", str(sysdir / "gh-config")) in list(zip(argv, argv[1:]))
    assert ("--ro-bind", "/dev/null", str(sysdir / "token")) in pairs
    assert argv.index(str(sysdir / "gh-config")) > argv.index(str(sysdir))


def test_a_revoked_grant_starts_nothing_and_an_unreadable_record_counts_as_live(env, monkeypatch):
    """codex-2: reap marks the grant revoked under its lock; a start after that is refused, and a
    record reap can't read is never taken as "nothing left"."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    d = os.path.dirname(path)
    Path(d, broker.PIDS_NAME).write_text("garbage\n")
    assert broker.live(d) is None and broker.reap(path) is False
    assert os.path.exists(os.path.join(d, broker.REVOKED_NAME))
    with pytest.raises(broker.SpecError, match="time for commands is up"):
        broker.load_spec(spec_env(path))
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    with pytest.raises(broker.SpecError):
        broker.run(spec, "true", 5)
    assert not started


def test_a_sandbox_that_cant_be_recorded_is_killed(env, monkeypatch):
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    monkeypatch.setattr(broker, "_record", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    killed = []
    monkeypatch.setattr(broker, "_kill_group", killed.append)
    with pytest.raises(OSError):
        broker._start(spec, fake_bwrap(), "x", {"PATH": os.environ["PATH"]})
    assert killed


def test_slot_and_copy_stay_while_a_sandbox_may_run(env):
    """codex-3: a read slot with a live process noted keeps its files; a stale thread's copies
    stay while a grant beside one records a sandbox that may run."""
    slot = snapshot.take_slot()
    Path(slot.path, "x.txt").write_text("x")
    snapshot.note_process(slot, os.getpid())
    snapshot.give_slot(slot)
    assert Path(slot.path, "x.txt").exists()
    # The sweep ends a stale thread's grants as the worker would: a sandbox it can't end (here,
    # this test process, which ignores nothing but is checked by start time) keeps the copies.
    copy, path = grant()
    d = os.path.dirname(path)
    Path(d, broker.PIDS_NAME).write_text("bad\n")
    assert snapshot._commands_left(Path(copy).parent)
    assert os.path.exists(os.path.join(d, broker.REVOKED_NAME))  # and no command starts now
    Path(d, broker.PIDS_NAME).write_text("")
    assert not snapshot._commands_left(Path(copy).parent) and not os.path.exists(d)


def test_a_command_is_gated_until_recorded_and_lands_on_the_workers_slot_record(env, tmp_path, monkeypatch):
    """codex-2/3/5: the sandbox's pid is in the grant's record and the worker's slot record
    (named in the grant, whatever this process's state directory) before it runs anything; a
    sandbox whose recording fails runs nothing."""
    procs = tmp_path / "worker-state" / "3.procs"
    procs.parent.mkdir()
    (procs.parent / "3.owner").write_text("tok")
    copy, path = grant(slot_procs=str(procs), slot_owner="tok")
    spec = broker.load_spec(spec_env(path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "server-state"))
    marker = Path(copy, "ran")
    env_ = {"PATH": os.environ["PATH"]}
    proc, recs = broker._start(spec, fake_bwrap(), f"touch {marker}", env_)
    proc.wait()
    rec = Path(os.path.dirname(path), broker.PIDS_NAME).read_text().split()
    assert rec[0] == str(proc.pid) and procs.read_text().split()[0] == str(proc.pid)
    assert [r[0] for r in recs] == [proc.pid, proc.pid]  # the fake names itself as the init
    assert marker.exists()  # the gate opened once both were recorded
    marker.unlink(missing_ok=True)
    monkeypatch.setattr(broker, "_record", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        broker._start(spec, fake_bwrap(), f"touch {marker}", env_)
    time.sleep(0.3)
    assert not marker.exists()


def test_a_start_after_the_grant_is_gone_is_refused(env):
    """codex-2: a call that opened the lock before a reap removed the grant finds it gone."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    assert broker.reap(path) and not os.path.exists(spec.dir)
    os.mkdir(spec.dir, 0o700)  # even a directory re-made at the same place holds no grant
    with pytest.raises(broker.SpecError):
        broker._start(spec, fake_bwrap(), "true", {"PATH": os.environ["PATH"]})


def fake_bwrap() -> list[str]:
    """argv for ``broker._start`` with a stand-in for bwrap: drops ``--seccomp N --`` and runs the rest."""
    import tempfile
    d = tempfile.mkdtemp()
    p = Path(d, "fakewrap")
    p.write_text(f"#!{sys.executable}\n"
                 "import os, sys\n"
                 "a = sys.argv[1:]\n"
                 "if '--info-fd' in a:\n"
                 "    i = a.index('--info-fd'); fd = int(a[i + 1]); del a[i:i + 2]\n"
                 "    os.write(fd, ('{\"child-pid\": %d}' % os.getpid()).encode()); os.close(fd)\n"
                 "a = a[2:]\n"
                 "if a and a[0] == '--': a = a[1:]\n"
                 "os.execvp(a[0], a)\n")
    p.chmod(0o755)
    return [str(p), "--seccomp", "0"]


def test_records_need_a_start_time():
    assert broker._parse("123 linux:456") == (123, "linux:456")
    assert broker._parse("123 -") is None and broker._parse("123") is None


def test_a_fixed_mount_inside_a_masked_path_is_left_out(env, tmp_path, monkeypatch):
    """codex-1: a credential root that holds a fixed mount hides all of it."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    creds = tmp_path / "creds"
    (creds / "ssl").mkdir(parents=True)
    monkeypatch.setattr(broker, "SYSTEM_DIRS", (str(creds / "ssl"),))
    argv = broker.bwrap_argv(spec, "", "/home/u", [str(creds)], 7)
    assert not any(str(creds) in a for a in argv)
    assert os.path.isabs(argv[0]) or argv[0] == "bwrap"


def test_a_host_that_cant_set_up_namespaces_gets_no_commands(env, monkeypatch, tmp_path):
    """codex-4: a bwrap isn't enough; the setup is tried, and its failure is the reason."""
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\necho 'bwrap: loopback: Failed to create NETLINK_ROUTE socket' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(launcher, "FIXED", (str(fake),))
    monkeypatch.setattr(broker, "_PROBE", {})
    # Wherever the tests run, a host that gets as far as the setup.
    monkeypatch.setattr(broker.platform, "system", lambda: "Linux")
    why = broker.unavailable()
    assert why and "NETLINK_ROUTE" in why


def test_the_grant_is_checked_against_the_workers_work_root(env, tmp_path, monkeypatch):
    """codex-5: the MCP server may run with another HOME/XDG_STATE_HOME; the worker names its
    work root beside the grant, and the turn's environment carries both."""
    copy, path = grant()
    work = broker.work_top()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "elsewhere"))
    assert broker.work_top() != work
    with pytest.raises(broker.SpecError, match="not agent-bus's"):
        broker.load_spec(spec_env(path))
    assert broker.load_spec({**spec_env(path), broker.WORK_ENV: work}).copy == copy
    with pytest.raises(broker.SpecError, match="not agent-bus's"):
        broker.load_spec({**spec_env(path), broker.WORK_ENV: str(tmp_path)})


def test_path_names_the_mounted_directories(env, tmp_path):
    """codex-6: a PATH entry that is a symlink is replaced by the directory bound for it."""
    real = tmp_path / "store" / "bin"
    real.mkdir(parents=True)
    link = tmp_path / "profile-bin"
    link.symlink_to(real)
    path, binds = broker.sandbox_path(f"{link}:relative:{real}", [], [])
    assert path.split(os.pathsep) == [str(real)] and binds == [str(real)]


def test_the_probe_counts_only_a_permission_refusal_of_agys_terminal(env):
    """codex-7: agy's own permission-check failure counts (replayed from its real stream); a
    run_command that ran and failed, or left its trace, doesn't."""
    from test_observability import STREAMS, replay
    events = []
    ad = replay(env, "antigravity", STREAMS / "antigravity-denied-command.jsonl")
    ad.run("prompt", str(env["repo"]), 30, lambda kind, text, *a: events.append((kind, text)))
    assert broker.agy_terminal_denied(events, ran=False) is True
    assert broker.agy_terminal_denied(events, ran=True) is False
    ran_and_failed = [("tool", "run_command touch terminal-ran"),
                      ("tool_failed", "run_command: touch: cannot touch 'terminal-ran': Permission denied")]
    assert broker.agy_terminal_denied(ran_and_failed, ran=False) is False
    assert broker.agy_terminal_denied([("tool_failed", "run_command")], ran=False) is False
    assert broker.agy_terminal_denied([("tool", "run_command id")], ran=False) is False  # called, and it ran
    # Not called (codex-4, t-6daba8): inconclusive, whatever else failed.
    assert broker.agy_terminal_denied([("tool_failed", "read_file: permission check failed")], ran=False) is None


def test_a_recycled_slot_refuses_a_late_registration(env):
    """codex-3: a start still pending from a job whose slot went to another job never registers
    (so its gate never opens); one registered first keeps the slot from the new taker."""
    old = snapshot.take_slot()
    procs = snapshot.procs_path(old)
    snapshot.give_slot(old)
    new = snapshot.take_slot()
    assert new.k == old.k and new.owner != old.owner
    with pytest.raises(OSError, match="another job"):
        snapshot.register_process(procs, old.owner, os.getpid(), "x")
    copy, path = grant(slot=new.path, slot_procs=procs, slot_owner=old.owner)
    spec = broker.load_spec(spec_env(path))
    marker = Path(copy, "ran")
    with pytest.raises(OSError):
        broker._start(spec, fake_bwrap(), f"touch {marker}", {"PATH": os.environ["PATH"]})
    time.sleep(0.3)
    assert not marker.exists()
    # The current owner registers; then the slot is busy and isn't handed out again.
    snapshot.register_process(procs, new.owner, os.getpid(), procinfo_start())
    snapshot.give_slot(new)
    again = snapshot.take_slot()
    assert again is None or again.k != new.k


def procinfo_start():
    from agent_bus import procinfo
    return procinfo.start_time(os.getpid())


def test_the_allow_rule_names_the_server_as_agy_does(env, tmp_path, monkeypatch):
    """Live probe, agy 1.5.27: a plugin's MCP server is <plugin>_<server> in agy's rules.  The
    configured server is found under each name agy gives it; a commands turn goes through agent-bus's
    own plugin (recipe 22, #424), so its rule names that plugin's server."""
    home = tmp_path / "h"
    cfgdir = home / ".gemini" / "config"
    plugin = cfgdir / "plugins" / "bus-dir"
    plugin.mkdir(parents=True)
    (plugin / "mcp_config.json").write_text(json.dumps({"mcpServers": {"agent-bus": {"command": "/bin/true"}}}))
    monkeypatch.setenv("HOME", str(home))
    ad = adapter("antigravity", cfg.Config.load())
    assert ad._agent_bus_server()[1] == ["bus-dir_agent-bus"]
    (plugin / "plugin.json").write_text(json.dumps({"name": "agent-bus"}))
    assert ad._agent_bus_server()[1] == ["agent-bus_agent-bus", "bus-dir_agent-bus"]
    assert ad.broker_rules() == [f"mcp({ad.peer_plugin()[0]}_agent-bus/run_in_copy)"]
    (cfgdir / "mcp_config.json").write_text(json.dumps({"mcpServers": {"agent-bus": {"command": "/bin/true"}}}))
    assert ad._agent_bus_server()[1] == ["agent-bus"]


@live
def test_live_a_background_process_doesnt_outlive_the_call(env):
    """codex-2, t-6daba8: run returns once the whole sandbox is gone, the namespace's init and
    every process under it included, not when bwrap's monitor is."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    mark = "agentbusbg" + os.urandom(4).hex()
    r = broker.run(spec, f"(exec -a {mark} sleep 300) & echo started", 20)
    assert "started" in r.output and r.exit_code == 0
    left = subprocess.run(["pgrep", "-f", mark], capture_output=True, text=True).stdout.split()
    assert not left
    recs = [broker._parse(x) for x in Path(os.path.dirname(path), broker.PIDS_NAME).read_text().splitlines()]
    assert len(recs) == 2 and recs[0][0] != recs[1][0]  # the monitor and the namespace's init
    assert broker.live(os.path.dirname(path)) is False


def test_a_sweep_ends_the_old_allocation_before_emptying_a_slot(env):
    """codex-3, t-6daba8: a crashed worker's slot, emptied by a sweep, takes no late registration."""
    slot = snapshot.take_slot()
    procs = snapshot.procs_path(slot)
    snapshot.release(slot.fd)  # the worker died holding it
    snapshot.sweep_slots()
    with pytest.raises(OSError, match="another job"):
        snapshot.register_process(procs, slot.owner, os.getpid(), "x")



def test_a_failed_start_leaves_no_descriptor_open(env, monkeypatch):
    """codex-6, t-6daba8: Popen failing (an oversized argument, say) closes every pipe end."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    fds = "/dev/fd"  # this process's descriptors, on Linux and macOS alike
    before = len(os.listdir(fds))

    def boom(*a, **k):
        raise OSError(7, "Argument list too long")
    monkeypatch.setattr(subprocess, "Popen", boom)
    for _ in range(5):
        with pytest.raises(OSError):
            broker._start(spec, fake_bwrap(), "x", {"PATH": os.environ["PATH"]})
    assert len(os.listdir(fds)) == before


def test_a_sandbox_that_doesnt_end_fails_the_call_and_ends_the_grant(env, monkeypatch):
    """codex-2, t-6daba8: run doesn't report a result while the sandbox may still run, and no
    further command starts in that copy."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    proc = subprocess.Popen(["sleep", "0.1"], stdout=subprocess.PIPE)
    monkeypatch.setattr(broker, "_start", lambda *a: (proc, [(proc.pid, None)]))
    monkeypatch.setattr(broker, "_end", lambda recs, wait_s: False)
    with pytest.raises(broker.SpecError, match="didn't end"):
        broker.run(spec, "true", 5)
    with pytest.raises(broker.SpecError, match="time for commands is up"):
        broker.load_spec(spec_env(path))
    proc.wait()
    proc.stdout.close()


def test_a_process_whose_identity_cant_be_read_counts_as_running(env, monkeypatch):
    """codex-2, t-80e0fb: never signalled, never taken as gone; the copy and the slot stay."""
    from agent_bus import procinfo
    copy, path = grant()
    d = os.path.dirname(path)
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        start = procinfo.start_time(sleeper.pid)
        Path(d, broker.PIDS_NAME).write_text(f"{sleeper.pid} {start}\n")
        slot = snapshot.take_slot()
        snapshot.note_process(slot, sleeper.pid)  # with its real start time, before it turns unreadable
        assert f"{sleeper.pid} {start}" in Path(snapshot.procs_path(slot)).read_text()
        monkeypatch.setattr(procinfo, "start_time", lambda pid: None)
        assert broker._state(sleeper.pid, start) == "unknown"
        assert broker._end([(sleeper.pid, start)], wait_s=0.2) is False and sleeper.poll() is None  # not signalled
        assert broker.reap(path, wait_s=0.2) is False and os.path.exists(d)
        assert snapshot._busy(slot.k)
        snapshot.release(slot.fd)
    finally:
        sleeper.kill()
        sleeper.wait()


def test_the_gate_stays_shut_past_the_deadline(env, monkeypatch):
    """codex-1, t-80e0fb: setup that runs past the grant's time opens no gate."""
    copy, path = grant(deadline=time.time() + broker.DEADLINE_MARGIN_S + 3)
    spec = broker.load_spec(spec_env(path))
    real = broker._child_pid

    def slow(fd, proc):
        time.sleep(2.5)
        return real(fd, proc)
    monkeypatch.setattr(broker, "_child_pid", slow)
    marker = Path(copy, "ran")
    with pytest.raises(broker.SpecError, match="time for commands is up"):
        broker._start(spec, fake_bwrap(), f"touch {marker}", {"PATH": os.environ["PATH"]})
    time.sleep(0.3)
    assert not marker.exists()


def test_a_grant_this_server_ended_stays_ended(env, monkeypatch):
    """codex-3, t-80e0fb: the revocation is under the grant's lock, and a grant ended in memory
    starts nothing even if its mark on disk is gone."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    assert broker.revoke(spec.dir) and os.path.exists(os.path.join(spec.dir, broker.REVOKED_NAME))
    os.unlink(os.path.join(spec.dir, broker.REVOKED_NAME))
    monkeypatch.setattr(broker, "_REVOKED", {spec.dir})
    with pytest.raises(broker.SpecError):
        broker._start(spec, fake_bwrap(), "true", {"PATH": os.environ["PATH"]})


def test_giving_a_slot_back_ends_its_allocation(env):
    """codex-3, t-80e0fb: a late registration for a slot its job gave back is refused."""
    slot = snapshot.take_slot()
    procs = snapshot.procs_path(slot)
    snapshot.give_slot(slot)
    with pytest.raises(OSError, match="another job"):
        snapshot.register_process(procs, slot.owner, os.getpid(), "x")



def test_an_ended_grant_cant_be_reopened_by_its_removal(env):
    """codex-1, t-e353de: revoke renames the grant away under the lock, so a removal that unlinks
    the mark first (or stops halfway) leaves nothing a start can use."""
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    assert broker.revoke(spec.dir)
    os.unlink(os.path.join(spec.dir, broker.REVOKED_NAME))  # as a removal might, first
    assert not os.path.exists(path)
    with pytest.raises(broker.SpecError):
        broker.load_spec(spec_env(path))
    with pytest.raises(broker.SpecError):
        broker._start(spec, fake_bwrap(), "true", {"PATH": os.environ["PATH"]})
