"""#17 stage 1: a review's peers may run commands in a disposable writable copy of the pinned
head, in a repo that opts in (``peer_commands``), confined by the CLI's own sandbox (Codex
only, so far), with network to public hosts only when web search is on, and without the
user's credentials."""
import json
import os

import pytest

from agent_bus import config as cfg
from agent_bus import headbuild, prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.peers import CODEX_PROFILE, adapter, credential_paths, scrubbed
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_read_repos import calls, set_repos
from test_review_rounds import git_repo


def flag_values(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def opt_in(env, **entry):
    set_repos(env, [{"path": str(env["repo"]), "peer_commands": True, **entry}])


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


def codex_argv(env, commands, resume_id=None, args=None):
    if args is not None:
        conf = env["tmp"] / "config" / "agent-bus" / "config.json"
        data = json.loads(conf.read_text())
        data["peers"]["codex"]["args"] = args
        conf.write_text(json.dumps(data))
    ad = adapter("codex", cfg.Config.load())
    ad.mcp_servers = lambda cwd: []
    ad.commands = commands
    return ad.invocation("p", resume_id, commands["copy"] if commands else str(env["repo"]), []).argv


def test_codex_runs_commands_under_agent_bus_profile(env):
    copy, read = str(env["tmp"] / "w" / "copy"), str(env["tmp"] / "w")
    for network in (False, True):
        a = codex_argv(env, {"copy": copy, "read": read, "network": network},
                       args=["-c", 'sandbox_mode="danger-full-access"', "-c", "permissions.x.filesystem={}",
                             "-c", 'default_permissions="x"', "--add-dir", "/elsewhere", "-c",
                             "shell_environment_policy.inherit=\"all\"", "-c", "features.network_proxy.enabled=false"])
        configs = flag_values(a, "-c")
        assert not any(c.startswith(("sandbox_mode", "permissions.x", 'default_permissions="x"')) for c in configs)
        assert "--add-dir" not in a and "/elsewhere" not in a
        assert f'default_permissions="{CODEX_PROFILE}"' in configs
        assert 'shell_environment_policy.inherit="core"' in configs
        assert 'shell_environment_policy.inherit="all"' not in configs
        table = next(c for c in configs if c.startswith(f"permissions.{CODEX_PROFILE}.filesystem="))
        fs = {}
        for part in table.split("=", 1)[1].strip("{}").split(", "):
            k, v = part.rsplit("=", 1)
            fs[json.loads(k)] = json.loads(v)
        assert fs[":root"] == "read" and fs[copy] == "write" and fs[read] == "read"
        assert [k for k, v in fs.items() if v == "write"] == [copy]
        for path in credential_paths():
            assert fs[path] == "none", path
        assert fs[str(cfg.state_dir())] == "none"  # the database's directory, so not the database again
        assert str(cfg.db_path()) not in fs
        assert (f"permissions.{CODEX_PROFILE}.network.enabled=true" in configs) == network
        assert ("features.network_proxy.enabled=true" in configs) == network
        assert (f'permissions.{CODEX_PROFILE}.network.domains={{"*"="allow"}}' in configs) == network
        assert (f"permissions.{CODEX_PROFILE}.network.enabled=false" in configs) == (not network)
        assert "features.network_proxy.enabled=false" not in configs
    # A resumed session is told its new copy: codex otherwise runs where it ran before.
    a = codex_argv(env, {"copy": copy, "read": read, "network": False}, resume_id="sess-1")
    assert a[a.index("exec"):a.index("resume")] == ["exec", "-C", copy]
    # A read-only turn is as before.
    a = codex_argv(env, None, args=[])
    assert 'sandbox_mode="read-only"' in flag_values(a, "-c") and not any(
        "permissions" in c for c in flag_values(a, "-c"))


def test_work_copy_is_writable_and_removable(env):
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
    assert copy.startswith(str(snapshot.root() / "t-abc" / ".work"))
    assert os.readlink(os.path.join(copy, "link")) == "d/f.txt"
    with open(os.path.join(copy, "d", "f.txt"), "a") as f:
        f.write("y")
    assert os.access(os.path.join(copy, "run.sh"), os.X_OK)
    open(os.path.join(copy, "d", "new"), "w").close()
    assert (src / "d" / "f.txt").read_text() == "x"  # the snapshot is untouched
    snapshot.remove(snapshot.Path(copy))
    assert not os.path.exists(copy)


def run_review(env, monkeypatch, reviewers=("codex", "claude")):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    monkeypatch.setenv("FAKE_LOG_ENV", "GH_TOKEN,SSH_AUTH_SOCK,AWS_SECRET_ACCESS_KEY,GIT_TERMINAL_PROMPT")
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/agent.sock")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=list(reviewers))["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    return tid, {c["agent"]: c for c in calls(env)}


def test_an_opted_in_review_runs_codex_in_a_writable_copy(env, no_spawn, monkeypatch):
    opt_in(env)
    tid, by = run_review(env, monkeypatch)
    codex, claude = by["codex"], by["claude"]
    work = str(snapshot.root() / tid / ".work") + os.sep
    assert codex["cwd"].startswith(work) and codex["cwd_writable"]
    assert not os.path.exists(codex["cwd"])  # removed after the turn
    assert codex["env"] == {"GH_TOKEN": None, "SSH_AUTH_SOCK": None, "AWS_SECRET_ACCESS_KEY": None,
                            "GIT_TERMINAL_PROMPT": "0"}
    assert f'default_permissions="{CODEX_PROFILE}"' in flag_values(codex["argv"], "-c")
    # Web search is on, so the shell reaches public hosts.
    assert f"permissions.{CODEX_PROFILE}.network.enabled=true" in flag_values(codex["argv"], "-c")
    note = prompts.PEER_COMMANDS.format(network=prompts.PEER_COMMANDS_NET)
    assert note in codex["prompt"] and prompts.SNAPSHOT_CWD not in codex["prompt"]
    # Claude can't confine commands yet: its turn is the read-only one, and its env as before.
    assert not claude["cwd"].startswith(work) and "disposable, writable copy" not in claude["prompt"]
    assert prompts.PEER_COMMANDS_NET not in claude["prompt"]
    assert claude["env"]["GH_TOKEN"] == "secret"


def test_web_search_off_means_no_network(env, no_spawn, monkeypatch):
    opt_in(env, web_search=False)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    configs = flag_values(by["codex"]["argv"], "-c")
    assert f"permissions.{CODEX_PROFILE}.network.enabled=false" in configs
    assert "features.network_proxy.enabled=true" not in configs
    assert prompts.PEER_COMMANDS.format(network=prompts.PEER_COMMANDS_NO_NET) in by["codex"]["prompt"]


def test_without_the_opt_in_codex_stays_read_only(env, no_spawn, monkeypatch):
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    codex = by["codex"]
    assert 'sandbox_mode="read-only"' in flag_values(codex["argv"], "-c")
    assert ".work" not in codex["cwd"] and codex["env"]["GH_TOKEN"] == "secret"
    assert prompts.SNAPSHOT_CWD in codex["prompt"]


def test_the_prompt_forbids_the_whole_suite():
    # The owner's rule (2026-12-03): the author and CI run the suite; reviewers check findings.
    assert ("Run only targeted checks needed to confirm or rule out a specific finding (a single test\n"
            "file or test, a small repro script, rg/grep, a quick build of one target). Never run the\n"
            "project's whole test suite or `nix flake check`: the author and CI already run them.") \
        in prompts.PEER_COMMANDS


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


def test_the_state_is_masked_around_the_threads_own_snapshot(env):
    # Codex can't open a path up again inside one it masked, nor mask one inside another, so
    # the way down to the thread's snapshot stays readable and everything beside it is listed.
    state = cfg.state_dir()
    keep = snapshot.root() / "t-mine"
    for d in (keep / "head", snapshot.root() / "t-other", state / "logs"):
        d.mkdir(parents=True, exist_ok=True)
    cfg.db_path().write_text("")
    paths = credential_paths(("/elsewhere/codex-home",), keep=str(keep))
    assert str(snapshot.root() / "t-other") in paths and str(state / "logs") in paths
    assert str(cfg.db_path()) in paths and f"{cfg.db_path()}-wal" in paths
    assert not any(str(keep).startswith(p) or p.startswith(str(keep)) for p in paths)
    assert str(state) not in paths and "/elsewhere/codex-home" in paths
    assert all(not (q != p and p.startswith(q + os.sep)) for p in paths for q in paths)
