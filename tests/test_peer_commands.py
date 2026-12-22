"""#17 stage 1: a review's peers may run commands in a disposable writable copy of the pinned
head, in a repo that opts in (``peer_commands``), confined by the CLI's own sandbox (Codex
only, so far), with network to public hosts only when web search is on, and without the
user's credentials."""
import json
import os
import re
import sys
import time
import tomllib

import pytest

from agent_bus import config as cfg
from agent_bus import headbuild, peers, prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.peers import CODEX_PROFILE, PEER_SHELL_STARTUP, Invocation, PeerSetupError, adapter, credential_paths, scrubbed
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_read_repos import calls, library, set_repos
from test_review_rounds import git_repo


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def flag_values(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def conf_data(env):
    return json.loads((env["tmp"] / "config" / "agent-bus" / "config.json").read_text())


def write_conf(env, data):
    (env["tmp"] / "config" / "agent-bus" / "config.json").write_text(json.dumps(data))


def opt_in(env, *more, **entry):
    set_repos(env, [{"path": str(env["repo"]), "peer_commands": True, **entry}, *more])


def test_the_repo_opts_in_and_any_covering_false_wins(env):
    repo = str(env["repo"])
    assert not cfg.Config.load().peer_commands(repo)  # off by default
    assert not cfg.Config.load().uses_peer_commands()
    set_repos(env, [{"path": str(env["tmp"]), "peer_commands": True}])
    assert cfg.Config.load().peer_commands(repo) and cfg.Config.load().uses_peer_commands()
    set_repos(env, [{"path": str(env["tmp"]), "peer_commands": True}, {"path": repo, "peer_commands": False}])
    assert not cfg.Config.load().peer_commands(repo)
    set_repos(env, [{"path": repo, "web_search": False}])  # web_search doesn't opt in
    assert not cfg.Config.load().peer_commands(repo)
    set_repos(env, [{"path": repo, "peer_commands": "yes"}])
    with pytest.raises(ValueError, match="peer_commands must be true or false"):
        cfg.Config.load().peer_commands(repo)


def test_scrubbed_drops_credentials_but_keeps_the_clis_own():
    env = {"GH_TOKEN": "x", "GITHUB_TOKEN": "x", "SSH_AUTH_SOCK": "/s", "AWS_PROFILE": "p", "AWS_SECRET_ACCESS_KEY": "k",
           "GOOGLE_APPLICATION_CREDENTIALS": "/c", "GIT_CONFIG_KEY_0": "credential.helper", "NPM_TOKEN": "x",
           "MY_SERVICE_PASSWORD": "x", "OPENAI_API_KEY": "sk", "PATH": "/bin", "HOME": "/h", "LANG": "C"}
    out = scrubbed(env, keep=("OPENAI_API_KEY",))
    assert out == {"OPENAI_API_KEY": "sk", "PATH": "/bin", "HOME": "/h", "LANG": "C"}


def codex(env, commands, args=None):
    if args is not None:
        data = conf_data(env)
        data["peers"]["codex"]["args"] = args
        write_conf(env, data)
    ad = adapter("codex", cfg.Config.load())
    ad.mcp_servers = lambda cwd: []
    ad.commands = commands
    return ad


def codex_argv(env, commands, resume_id=None, args=None):
    ad = codex(env, commands, args)
    return ad.invocation("p", resume_id, commands["copy"] if commands else str(env["repo"]), []).argv


def filesystem(configs):
    table = next(c for c in configs if c.startswith(f"permissions.{CODEX_PROFILE}.filesystem="))
    return tomllib.loads("fs = " + table.split("=", 1)[1])["fs"]


def test_codex_runs_commands_under_agent_bus_profile(env):
    copy = str(snapshot.work_root() / "t-x" / "copy")
    widen = ["-c", 'sandbox_mode="danger-full-access"', "-c", "permissions.x.filesystem={}", "-c",
             'default_permissions="x"', "--add-dir", "/elsewhere", "-c", 'shell_environment_policy.inherit="all"',
             "-c", 'shell_environment_policy.set={GH_TOKEN="t"}', "-c", "features.network_proxy.allow_local_binding=true",
             "-c", "features={network_proxy={enabled=true}}", "-c", "allow_login_shell=true", "--profile", "wide"]
    for network in (False, True):
        a = codex_argv(env, {"copy": copy, "network": network, "tag": "j-1"}, args=widen)
        configs = flag_values(a, "-c")
        for bad in ("sandbox_mode", "permissions.x", 'default_permissions="x"', 'shell_environment_policy.inherit="all"',
                    "shell_environment_policy.set={GH", "features.network_proxy.allow_local_binding=true", "features=",
                    "allow_login_shell=true"):
            assert not any(c.startswith(bad) for c in configs), bad
        assert "--add-dir" not in a and "/elsewhere" not in a and "--profile" not in a and "wide" not in a
        assert "--ignore-user-config" in a
        assert f'default_permissions="{CODEX_PROFILE}"' in configs
        assert 'shell_environment_policy.inherit="core"' in configs and "allow_login_shell=false" in configs
        assert "features.shell_snapshot=false" in configs  # it sources ~/.bashrc into commands
        # With network on, the one startup file is agent-bus's own, setting NO_PROXY (#356).
        startup = PEER_SHELL_STARTUP
        zdot, bash_env = (startup.parent, startup) if network else (f"{copy}.no-startup-files", "")
        assert ('shell_environment_policy.set={"AGENT_BUS_PEER"="j-1", "GIT_TERMINAL_PROMPT"="0", '
                f'"ZDOTDIR"="{zdot}", "BASH_ENV"="{bash_env}", "ENV"="", "SHLVL"="1"}}') in configs
        fs = filesystem(configs)
        assert fs[":root"] == "read" and fs[copy] == "write"
        assert [k for k, v in fs.items() if v != "none"] == [":root", copy]
        for path in (str(cfg.state_dir()), str(snapshot.work_root().parent), str(cfg.config_path().parent)):
            assert fs[path] == "none", path  # the config's directory (XDG_CONFIG_HOME/agent-bus)
        assert (f"permissions.{CODEX_PROFILE}.network.enabled=true" in configs) == network
        assert ("features.network_proxy.enabled=true" in configs) == network
        assert ("features.network_proxy.allow_local_binding=false" in configs) == network
        assert (f'permissions.{CODEX_PROFILE}.network.domains={{"*"="allow"}}' in configs) == network
        assert (f"permissions.{CODEX_PROFILE}.network.enabled=false" in configs) == (not network)
    # A resumed session is told where it runs now: codex otherwise runs where it ran before,
    # and a read-only resume too (that directory may be gone).
    a = codex_argv(env, {"copy": copy, "network": False}, resume_id="sess-1", args=[])
    assert a[a.index("exec"):a.index("resume")] == ["exec", "-C", copy]
    a = codex(env, None).invocation("p", "sess-1", str(env["repo"]), []).argv
    assert a[a.index("exec"):a.index("resume")] == ["exec", "-C", str(env["repo"])]
    # A read-only turn is as before.
    a = codex_argv(env, None)
    assert 'sandbox_mode="read-only"' in flag_values(a, "-c") and "--ignore-user-config" not in a
    assert not any("permissions" in c for c in flag_values(a, "-c"))


def test_credential_paths_follow_the_turns_environment(env, tmp_path):
    xdg, gh, home = tmp_path / "xdg", tmp_path / "ghdir", tmp_path / "home2"
    real = tmp_path / "real-ssh"
    real.mkdir()
    (home).mkdir()
    os.symlink(real, home / ".ssh")
    paths = credential_paths({"XDG_CONFIG_HOME": str(xdg), "GH_CONFIG_DIR": str(gh), "HOME": str(home),
                              "CODEX_HOME": str(tmp_path / "cx"), "KUBECONFIG": f"{tmp_path}/k1:rel/k2"})
    assert str(home / ".ssh") not in paths  # bwrap can't mask a symlink: its target is masked
    for p in (xdg / "gh", xdg / "git" / "credentials", gh, home / ".bashrc", home / ".zshenv", home / ".profile", real, home / ".codex", tmp_path / "cx",
              tmp_path / "k1", cfg.state_dir(), cfg.config_path().parent, snapshot.work_root().parent):
        assert str(p) in paths, p
    assert "rel/k2" not in paths
    # The worker's own stores and other participants' too, not only this turn's.
    worker_gh, other = tmp_path / "worker-gh", tmp_path / "other-codex"
    os.environ["GH_CONFIG_DIR"] = str(worker_gh)
    try:
        paths = credential_paths({"HOME": str(home)}, also=({"CODEX_HOME": str(other)},))
    finally:
        del os.environ["GH_CONFIG_DIR"]
    assert str(worker_gh) in paths and str(other) in paths
    # A path is resolved before `..` is cleaned up lexically.
    (tmp_path / "deep" / "x").mkdir(parents=True)
    os.symlink(tmp_path / "deep" / "x", tmp_path / "jump")
    paths = credential_paths({"GH_CONFIG_DIR": f"{tmp_path}/jump/../gh"})
    assert str(tmp_path / "deep" / "gh") in paths or not (tmp_path / "deep" / "gh").exists()
    (tmp_path / "deep" / "gh").mkdir()
    assert str(tmp_path / "deep" / "gh") in credential_paths({"GH_CONFIG_DIR": f"{tmp_path}/jump/../gh"})
    # A credential file linked from elsewhere into a masked directory: its target too.
    aws = home / ".aws"
    aws.mkdir()
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "aws-creds").write_text("x")
    os.symlink(tmp_path / "secrets" / "aws-creds", aws / "credentials")
    import socket
    sock_path = f"/tmp/ab-{os.getpid()}.sock"  # short: AF_UNIX paths are limited
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(sock_path)
    try:
        os.symlink(sock_path, aws / "daemon.sock")  # bwrap can't mask a socket: left out
        got = credential_paths({"HOME": str(home)})
    finally:
        srv.close()
        os.unlink(sock_path)
    assert str(tmp_path / "secrets" / "aws-creds") in got and sock_path not in got
    # The database is inside the state: only the outermost goes (codex can't mask nested paths).
    assert str(cfg.db_path()) not in paths
    assert all(not (q != p and p.startswith(q + os.sep)) for p in paths for q in paths)


def test_keyrings_cargo_and_named_startup_files_are_masked(env, tmp_path):
    zdot, rc = tmp_path / "zdot", tmp_path / "rc"
    rc.mkdir()
    (rc / "bash_env").write_text("export X=1")
    paths = credential_paths({"XDG_DATA_HOME": str(tmp_path / "data"), "CARGO_HOME": str(tmp_path / "cargo"),
                              "ZDOTDIR": str(zdot), "BASH_ENV": str(rc / "bash_env"), "ENV": str(tmp_path / "envrc")})
    for p in (tmp_path / "data" / "keyrings", tmp_path / "cargo" / "credentials",
              tmp_path / "cargo" / "credentials.toml", zdot / ".zshenv", zdot / ".zshrc", rc / "bash_env",
              tmp_path / "envrc"):
        assert str(p) in paths, p
    assert str(zdot) not in paths and str(tmp_path / "cargo") not in paths
    assert str(zdot / ".zshenv.zwc") in paths  # zsh reads a compiled startup file in its place
    # A directory named as a startup file isn't masked (it could hold the copy itself), nor a
    # device (a mask over /dev/null would break redirections).
    got = credential_paths({"BASH_ENV": str(rc), "ENV": "/dev/null"})
    assert str(rc) not in got and "/dev/null" not in got
    # bash expands the value: $VAR and ${VAR} are followed, from the same environment.
    got = credential_paths({"RCDIR": str(rc), "BASH_ENV": "${RCDIR}/bash_env", "ENV": "$RCDIR/sh_env"})
    assert str(rc / "bash_env") in got and str(rc / "sh_env") in got


def test_a_mask_with_a_glob_character_goes_to_codex_escaped_or_the_turn_is_refused(env, tmp_path, monkeypatch):
    commands = {"copy": str(snapshot.work_root() / "t-x" / "copy"), "network": False}
    tmp = os.path.realpath(tmp_path)
    configs = lambda: filesystem(flag_values(codex_argv(env, commands), "-c"))  # noqa: E731
    assert "glob_scan_max_depth" not in configs()  # no glob characters: as before
    # Braces are literal to codex outside a pattern.
    monkeypatch.setenv("BASH_ENV", f"{tmp}/rc{{1}}")
    assert configs()[f"{tmp}/rc{{1}}"] == "none"
    # A regular file, here a linked target found by the scan, goes in as a pattern that matches
    # only it: every glob character, brace and backslash after the directory codex walks escaped.
    keyrings = tmp_path / "data" / "keyrings"
    keyrings.mkdir(parents=True)
    (tmp_path / "login[old]{1}\\.keyring").write_text("x")
    os.symlink(tmp_path / "login[old]{1}\\.keyring", keyrings / "login.keyring")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    fs = configs()
    assert fs[f"{tmp}/login\\[old\\]\\{{1\\}}\\\\.keyring"] == "none" and fs["glob_scan_max_depth"] == 1
    assert not any(k.startswith(f"{tmp}/login[") for k in fs)
    # Deeper: the walk reaches it.
    (tmp_path / "rust?").mkdir()
    for name in ("credentials", "credentials.toml"):
        (tmp_path / "rust?" / name).write_text("x")
    monkeypatch.setenv("CARGO_HOME", f"{tmp}/rust?")
    fs = configs()
    assert fs[f"{tmp}/rust\\?/credentials"] == fs[f"{tmp}/rust\\?/credentials.toml"] == "none"
    assert fs["glob_scan_max_depth"] == 2 and f"{tmp}/rust?/credentials" not in fs
    # Refused: a directory (codex would mask none of its files); a path that doesn't exist (it
    # may appear as a directory, or under another spelling); a brace or backslash in the
    # directory codex walks, which it takes literally while its read checks don't; trailing
    # whitespace or a control character, which the walk's pattern loses.
    (tmp_path / "gpg[1]").mkdir()
    (tmp_path / "{a}").mkdir()
    (tmp_path / "{a}" / "n*").write_text("x")
    (tmp_path / "b\\c").mkdir()
    (tmp_path / "b\\c" / "n*").write_text("x")
    (tmp_path / "aws[1]\t").write_text("x")
    (tmp_path / "n[1] ").write_text("x")
    for var, value in (("GNUPGHOME", f"{tmp}/gpg[1]"), ("NETRC", f"{tmp}/missing[1]"),
                       ("NETRC", f"{tmp}/{{a}}/n*"), ("NETRC", f"{tmp}/b\\c/n*"),
                       ("AWS_SHARED_CREDENTIALS_FILE", f"{tmp}/aws[1]\t"), ("NETRC", f"{tmp}/n[1] ")):
        with monkeypatch.context() as m:
            m.setenv(var, value)
            with pytest.raises(PeerSetupError, match="can't mask it exactly"):
                configs()
    # A name a case-insensitive directory found under another spelling: the walk wouldn't.
    (tmp_path / "k[1]").write_text("x")
    assert peers._codex_glob_mask(f"{tmp}/k[1]") is not None
    monkeypatch.setattr(peers.os, "listdir", lambda d: ["K[1]"])
    assert peers._codex_glob_mask(f"{tmp}/k[1]") is None


def test_a_provider_named_in_args_keeps_its_key(env):
    ad = codex(env, None, args=["-c", 'model_providers.corp={name="c", base_url="https://x", env_key="CORP_TOKEN"}',
                                "-c", 'model_providers.other.env_key="OTHER_KEY"'])
    assert set(ad.model_auth_keep()) >= {"OPENAI_API_KEY", "CODEX_API_KEY", "CORP_TOKEN", "OTHER_KEY"}


def test_work_copy_is_writable_and_removable_even_when_locked_down(env):
    src = env["tmp"] / "snap"
    (src / "d").mkdir(parents=True)
    (src / "d" / "f.txt").write_text("x")
    (src / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(src / "run.sh", 0o555)
    os.chmod(src / "d" / "f.txt", 0o444)
    os.symlink("d/f.txt", src / "link")
    os.chmod(src / "d", 0o555)
    snap = snapshot.Snapshot(head="h", path=str(src), mode="full")
    copy = snapshot.work_copy(snap, "t-abc")
    assert copy.startswith(str(snapshot.work_root() / "t-abc") + os.sep)
    assert not copy.startswith(str(cfg.state_dir()) + os.sep)  # beside the state, not in it
    assert os.readlink(os.path.join(copy, "link")) == "d/f.txt"
    with open(os.path.join(copy, "d", "f.txt"), "a") as f:
        f.write("y")
    assert os.access(os.path.join(copy, "run.sh"), os.X_OK)
    assert (src / "d" / "f.txt").read_text() == "x"  # the snapshot is untouched
    # A command may leave a directory nobody can list.
    os.makedirs(os.path.join(copy, "a", "b"))
    open(os.path.join(copy, "a", "b", "f"), "w").close()
    os.chmod(os.path.join(copy, "a", "b"), 0)
    os.chmod(os.path.join(copy, "a"), 0o100)
    assert snapshot.remove(snapshot.Path(copy)) and not os.path.lexists(copy)


def background_adapter(env, script, emit_fails=False):
    ad = codex(env, {"copy": str(env["tmp"]), "network": False})
    ad.invocation = lambda *a, **k: Invocation(argv=["sh", "-c", script])
    return ad


def ended(pid: int, seconds: float = 5.0) -> bool:
    """Whether ``pid`` is gone within ``seconds``.  The killed background command is orphaned once
    its shell exits, so init (launchd on macOS) reaps it a moment later, and until then
    ``kill(pid, 0)`` still finds its zombie; a command that really survived (``sleep 60``) is still
    there when this gives up."""
    end = time.monotonic() + seconds
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def test_a_background_command_holding_stdout_doesnt_hold_the_turn(env):
    pid = env["tmp"] / "bg.pid"
    script = (f"sleep 60 & echo $! > {pid}; "
              "echo '{\"type\": \"thread.started\", \"thread_id\": \"s\"}'; "
              "echo '{\"type\": \"item.completed\", \"item\": {\"type\": \"agent_message\", \"text\": \"hi\"}}'")
    ad = background_adapter(env, script)
    start = time.monotonic()
    res = ad.run("p", str(env["tmp"]), 50, lambda k, t: None)
    assert time.monotonic() - start < 20 and not res.timed_out
    assert ended(int(pid.read_text()))


def test_a_failed_read_ends_the_process_group(env):
    pid = env["tmp"] / "bg.pid"
    script = (f"sleep 60 & echo $! > {pid}; "
              "echo '{\"type\": \"thread.started\", \"thread_id\": \"s\"}'; sleep 60")
    ad = background_adapter(env, script)

    def boom(*a):
        raise RuntimeError("event write failed")

    ad.parse_line = boom
    with pytest.raises(RuntimeError):
        ad.run("p", str(env["tmp"]), 50, boom)
    assert ended(int(pid.read_text()))


def run_review(env, monkeypatch, reviewers=("codex", "claude"), **kw):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    monkeypatch.setenv("FAKE_LOG_ENV", "GH_TOKEN,SSH_AUTH_SOCK,AWS_SECRET_ACCESS_KEY,GIT_TERMINAL_PROMPT")
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/agent.sock")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=list(reviewers), **kw)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    return tid, {c["agent"]: c for c in calls(env)}


def test_an_opted_in_review_runs_codex_in_a_writable_copy(env, no_spawn, monkeypatch):
    opt_in(env)
    tid, by = run_review(env, monkeypatch)
    codex_call, claude = by["codex"], by["claude"]
    work = str(snapshot.work_root() / tid) + os.sep
    assert codex_call["cwd"].startswith(work) and codex_call["cwd_writable"]
    assert not os.path.exists(codex_call["cwd"])  # removed after the turn
    assert codex_call["env"] == {"GH_TOKEN": None, "SSH_AUTH_SOCK": None, "AWS_SECRET_ACCESS_KEY": None,
                                 "GIT_TERMINAL_PROMPT": "0"}
    assert f'default_permissions="{CODEX_PROFILE}"' in flag_values(codex_call["argv"], "-c")
    # Web search is on, so the shell reaches public hosts.
    assert f"permissions.{CODEX_PROFILE}.network.enabled=true" in flag_values(codex_call["argv"], "-c")
    assert "- " + prompts.ACCESS_COMMANDS in codex_call["prompt"] and "rm -f" not in codex_call["prompt"]
    # The copy, its limits, PATH and network in one block under the head commit (#17, #343).
    block = prompts.FIRST_COPY_COMMANDS.format(brokered="", path=codex_call["cwd"], output=prompts.FIRST_OUTPUT.format(file="<path>"),
                                               adhoc=prompts.FIRST_ADHOC.format(rm=prompts.ADHOC_NO_RM),
                                               tools=prompts.COMMANDS_TOOLS_NONE, network=prompts.PEER_COMMANDS_NET)
    assert block in codex_call["prompt"] and "- Copy:" not in codex_call["prompt"]
    assert codex_call["prompt"].index("Head commit:") < codex_call["prompt"].index("This pass, in short:") \
        < codex_call["prompt"].index(block) < codex_call["prompt"].index("- Time: about")
    assert prompts.SNAPSHOT_CWD not in codex_call["prompt"]
    # The read-only snapshot is out of the commands' reach: the prompt names the copy instead.
    assert str(snapshot.root()) not in codex_call["prompt"] and codex_call["cwd"] in codex_call["prompt"]
    # Claude without offline_commands: its turn is the read-only one, and its env as before.
    assert not claude["cwd"].startswith(work) and "that copy is a writable one" not in claude["prompt"]
    assert claude["env"]["GH_TOKEN"] == "secret"


def test_web_search_off_means_no_network(env, no_spawn, monkeypatch):
    opt_in(env, web_search=False)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    configs = flag_values(by["codex"]["argv"], "-c")
    assert f"permissions.{CODEX_PROFILE}.network.enabled=false" in configs
    assert "features.network_proxy.enabled=true" not in configs
    assert prompts.PEER_COMMANDS_NO_NET in by["codex"]["prompt"] and prompts.PEER_COMMANDS_NET not in by["codex"]["prompt"]


def test_without_the_opt_in_codex_stays_read_only(env, no_spawn, monkeypatch):
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    codex_call = by["codex"]
    assert 'sandbox_mode="read-only"' in flag_values(codex_call["argv"], "-c")
    assert "-work" not in codex_call["cwd"] and codex_call["env"]["GH_TOKEN"] == "secret"
    assert flat(prompts.FIRST_WHERE_CWD) in flat(codex_call["prompt"])


def test_the_prompt_forbids_the_whole_suite():
    # The owner's rule (2026-12-03): the author and CI run the suite; reviewers check findings.
    flat = re.sub(r"\s+", " ", prompts.FIRST_COPY_COMMANDS)
    assert ("only targeted checks there that confirm or rule out a specific finding (one test file or "
            "test, a small repro script, rg/grep, a quick build of one target), never the whole test "
            "suite or `nix flake check`: the author and CI already run them.") in flat
    assert "never the whole test suite or `nix flake check`" in re.sub(r"\s+", " ", prompts.COMMANDS_BLOCK_BRIEF)
    # And only when needed (the owner, 2026-12-22), on every pass that may run commands.
    for text in (prompts.FIRST_COPY_COMMANDS, prompts.FOLLOWUP_COPY_COMMANDS, prompts.COMMANDS_BLOCK_BRIEF):
        assert "only when reading leaves a specific doubt" in re.sub(r"\s+", " ", text)


def test_a_head_build_must_name_peer_commands_when_config_uses_it(tmp_path, monkeypatch):
    monkeypatch.setattr(headbuild, "child_env", lambda *a, **k: dict(os.environ))
    out = tmp_path / "build"
    (out / "bin").mkdir(parents=True)
    script = out / "bin" / "agent-bus"
    script.write_text('#!/bin/sh\necho \'{"protocol": %d, "features": ["read_repos"]}\'\n' % headbuild.PROTOCOL)
    script.chmod(0o755)
    with pytest.raises(headbuild.Unusable, match="peer_commands"):
        headbuild.probe(str(out), ("peer_commands",))
    assert "peer_commands" in headbuild.FEATURES


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the fallback goes through /proc/self/fd")
def test_remove_works_without_chmod_on_a_symlink(env, monkeypatch):
    # Python < 3.13 or a kernel without fchmodat2 refuses follow_symlinks=False on Linux:
    # NotImplementedError, or ValueError with dir_fd.
    real = os.chmod

    def chmod(path, mode, *, dir_fd=None, follow_symlinks=True):
        if not follow_symlinks:
            if dir_fd is not None:
                raise ValueError("chmod: cannot use fd and follow_symlinks together")
            raise NotImplementedError("chmod: follow_symlinks unavailable on this platform")
        real(path, mode)

    monkeypatch.setattr(snapshot.os, "chmod", chmod)
    d, outside = env["tmp"] / "locked", env["tmp"] / "outside"
    (d / "a" / "b").mkdir(parents=True)  # a nested directory: chmod with dir_fd
    outside.mkdir(mode=0o500)
    os.symlink(outside, d / "link")  # a command's symlink: its target's mode is left alone
    real(d / "a", 0)
    assert snapshot.remove(d) and not d.exists()
    assert outside.stat().st_mode & 0o777 == 0o500


def test_another_participants_codex_home_is_masked(env, tmp_path):
    data = conf_data(env)
    data["participants"] = {"codex-b": {"harness": "codex", "codex_home": str(tmp_path / "home-b"), "account": "b"}}
    write_conf(env, data)
    copy = str(snapshot.work_root() / "t-x" / "copy")
    fs = filesystem(flag_values(codex_argv(env, {"copy": copy, "network": False}), "-c"))
    assert fs[str(tmp_path / "home-b")] == "none"


def test_a_symlinked_state_home_puts_the_copy_under_its_real_mask(env, tmp_path, monkeypatch):
    real = tmp_path / "persist-state"
    real.mkdir()
    os.symlink(real, tmp_path / "state-link")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-link"))
    src = tmp_path / "snap"
    src.mkdir()
    copy = snapshot.work_copy(snapshot.Snapshot(head="h", path=str(src), mode="full"), "t-ln")
    assert copy.startswith(str(real) + os.sep)
    fs = filesystem(flag_values(codex_argv(env, {"copy": copy, "network": False}), "-c"))
    assert fs[copy] == "write"
    masked = [p for p, v in fs.items() if v == "none" and copy.startswith(p + os.sep)]
    assert masked and all(p.startswith(str(real)) for p in masked)


def test_a_linked_credential_directory_is_scanned_at_its_target(tmp_path):
    home, dots, secrets = tmp_path / "h", tmp_path / "dotfiles" / "aws", tmp_path / "run-secrets"
    home.mkdir()
    dots.mkdir(parents=True)
    secrets.mkdir()
    (secrets / "aws-creds").write_text("x")
    os.symlink(dots, home / ".aws")
    os.symlink(secrets / "aws-creds", dots / "credentials")
    # Two levels below the directory too (gcloud's legacy_credentials/<account>/adc.json).
    acct = home / ".config" / "gcloud" / "legacy_credentials" / "me"
    acct.mkdir(parents=True)
    (secrets / "adc").write_text("x")
    os.symlink(secrets / "adc", acct / "adc.json")
    paths = credential_paths({"HOME": str(home)})
    assert str(secrets / "aws-creds") in paths and str(secrets / "adc") in paths


def test_configured_args_cant_repeat_ignore_user_config_or_enable_shell_snapshot(env):
    copy = str(snapshot.work_root() / "t-x" / "copy")
    a = codex_argv(env, {"copy": copy, "network": False},
                   args=["--ignore-user-config", "--enable", "shell_snapshot", "--enable=shell_snapshot"])
    assert a.count("--ignore-user-config") == 1 and "shell_snapshot" not in " ".join(a).replace(
        "features.shell_snapshot=false", "")
