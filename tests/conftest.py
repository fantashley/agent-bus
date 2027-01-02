import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_bus import config as cfg  # noqa: E402
from agent_bus.db import Bus  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_peer.py"


@pytest.fixture(autouse=True)
def no_real_state(tmp_path_factory):
    """Never the real state and config dirs, even in a test without ``env``: a worker's
    sweep there removed a running review's snapshot (#164).  With its own MonkeyPatch, so a
    test's ``monkeypatch.undo()`` never puts the real ones back (#166)."""
    home = tmp_path_factory.mktemp("xdg")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("XDG_STATE_HOME", str(home / "state"))
        mp.setenv("XDG_CONFIG_HOME", str(home / "config"))
        mp.delenv("AGENT_BUS_DB", raising=False)
        mp.delenv("AGENT_BUS_CONFIG", raising=False)
        yield


@pytest.fixture(autouse=True)
def system_bwrap(monkeypatch, tmp_path_factory):
    """The bwrap command turns are sandboxed with (#378) is never the host's in a test: the one
    fixed place agent-bus looks in holds a stand-in (an ELF header, never run), on every
    platform, and Codex is taken to accept it.  So a Codex command turn's PATH starts with its
    guard wherever the tests run; a test of the lookup itself sets ``launcher.FIXED`` or
    ``bwrap_path``, and one that runs a real sandbox asks for ``real_bwrap``."""
    from agent_bus import launcher
    fake = tmp_path_factory.mktemp("system-bin") / "bwrap"
    fake.write_bytes(b"\x7fELF\x02\x01\x01" + bytes(57))
    fake.chmod(0o755)
    monkeypatch.setattr(launcher, "FIXED", (str(fake),))
    monkeypatch.setattr(launcher, "supported", lambda: True)
    monkeypatch.setattr(launcher, "codex_takes", lambda real: None)
    return str(fake)


@pytest.fixture
def real_bwrap(monkeypatch):
    """The host's own bwrap as the system's, for a test that runs a real sandbox (skipped by its
    own mark where there is none)."""
    import shutil
    from agent_bus import launcher
    found = shutil.which("bwrap")
    monkeypatch.setattr(launcher, "FIXED", (os.path.realpath(found),) if found else ())
    return found


@pytest.fixture(autouse=True)
def not_in_agent_shell(monkeypatch):
    """Tests run the human's CLI commands, often from inside an agent's shell: hide the
    harness markers the CLI's guard looks for (#84).  Guard tests put them back."""
    from agent_bus import cli
    for var in (*cli.HARNESS_ENV, "AGENT_BUS_ALLOW_HUMAN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "harness_ancestor", lambda: None)
    # The provenance the human's commands record (#108): a plain terminal, never the test
    # run's own process chain (which may be an agent's, and holds this machine's paths).
    from agent_bus import provenance
    monkeypatch.setattr(provenance, "ancestry", lambda pid: (CLEAN_CHAIN, False))
    monkeypatch.setattr(provenance, "terminal", lambda: ("/dev/pts/0", True))


@pytest.fixture(autouse=True)
def one_worker_per_job(monkeypatch):
    """A job a test runs in-process (Worker(...).run(), run_job) must not also have been handed
    to a detached worker: the two race to claim it, and when the detached one wins (a loaded
    runner, the Nix sandbox) the test reads the thread before that worker posts, or without its
    own patches applied (#352).  Such a test fails here at once, every time; request
    ``no_spawn``.  Tests that request it, or patch worker.spawn themselves, replace this."""
    from agent_bus import worker
    real_spawn, real_run, spawned = worker.spawn, worker.Worker.run, set()

    def spawn(job_id):
        spawned.add(job_id)
        return real_spawn(job_id)

    def run(self, *a, **k):
        if self.job["id"] in spawned:
            pytest.fail(f"job {self.job['id']} was handed to a detached worker and is run in-process too: "
                        "request the no_spawn fixture (#352)")
        return real_run(self, *a, **k)

    monkeypatch.setattr(worker, "spawn", spawn)
    monkeypatch.setattr(worker.Worker, "run", run)


@pytest.fixture(autouse=True)
def roomy_discussion_search(monkeypatch):
    """A discussion's usage search gets DISCUSSION_SEARCH_S of wall-clock time (15 s), which a
    busy CI runner running tests in parallel could use up, dropping the search a test asserts on
    (#304).  Tests get far more; those about the limit set their own."""
    from agent_bus import worker
    monkeypatch.setattr(worker, "DISCUSSION_SEARCH_S", 600.0)


@pytest.fixture(autouse=True)
def not_this_machines_platform(monkeypatch):
    """The gate's inventory is of a Linux host unless a test says otherwise (the tests that set
    ``doctor.MACOS``), and never reads this machine's own macOS managed preferences."""
    from agent_bus import doctor
    monkeypatch.setattr(doctor, "MACOS", False)
    monkeypatch.setattr(doctor, "MDM_DIR", doctor.Path("/nonexistent/agent-bus-test/Managed Preferences"))


@pytest.fixture(autouse=True)
def ungated(monkeypatch):
    """The fake CLIs have no live isolation check (#32): the launch gate is off unless a test
    turns it on (``gated``)."""
    from agent_bus import isolation
    monkeypatch.setattr(isolation, "GATED", frozenset())


# A codex build whose cloud-config loading was read in its source (doctor.CODEX_CLOUD_VERIFIED).
VERIFIED_CODEX = "codex-cli 0.175.0"


@pytest.fixture
def gated(monkeypatch):
    """The launch gate on for codex, whose fake CLI says it's a verified build."""
    from agent_bus import isolation
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex"}))
    monkeypatch.setenv("FAKE_CODEX_VERSION", VERIFIED_CODEX)


def codex_auth(plan: str | None = None, mode: str = "chatgpt") -> str:
    """A CODEX_HOME/auth.json with a ChatGPT sign-in whose ID token claims ``plan``."""
    import base64
    claims = {"https://api.openai.com/auth": {"chatgpt_plan_type": plan}} if plan else {}
    token = "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"
    return json.dumps({"auth_mode": mode, "tokens": {"id_token": token}})


def pass_isolation(env, participant="codex", mode="read-only", repo=None, path=None, write="pass", mcp="pass",
                   dirs=None, plan=None):
    """Record a live check of ``participant``'s launch configuration as `doctor --live` would
    (#32), with an API-key sign-in in its CODEX_HOME so its cloud config is ruled out (``plan``:
    a ChatGPT sign-in on that plan instead; the fake CLI must say it's a verified build:
    ``gated``, or FAKE_CODEX_VERSION); returns the fingerprint.  Workers in other processes (a
    head build's) see it too."""
    from agent_bus import isolation
    from agent_bus.peers import adapter
    home = Path(os.environ["CODEX_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(codex_auth(plan) if plan else '{"auth_mode": "apikey"}')
    ad = adapter(participant, cfg.Config.load(), repo=repo)
    if path is None and mode in isolation.COMMAND_MODES:
        path = ad.commands_path(dirs or [])  # as a worker gives it: the pinned bwrap's guard first (#378)
    desc, problems = isolation.describe(env["bus"], ad, mode, repo or "/", repo or "/", path, dirs)
    assert not problems, problems
    fp = isolation.fingerprint(desc)
    env["bus"].add_isolation_check(fp, participant, mode, write, mcp, desc, [["OK", "turn:fresh", ""]])
    return fp


def agy_prompt(inv):
    """The prompt an Antigravity launch sends: one user message on stdin (recipe 28), then its end."""
    assert inv.argv[inv.argv.index("--input-format") + 1] == "stream-json" and "--print" not in inv.argv
    (line,) = inv.stdin.splitlines()
    said = json.loads(line)
    assert said["event"] == "user" and said["message"]["role"] == "user" and not inv.keep_stdin
    return said["message"]["content"]


def agy_reads(argv):
    """The directories an Antigravity launch lets its turn read by an allow rule (recipe 25)."""
    allow = json.loads(argv[argv.index("--settings") + 1])["permissions"].get("allow", [])
    return [r[len("read_file("):-1] for r in allow if r.startswith("read_file(")]


# A human's terminal as tests' provenance records see it: a shell under a terminal emulator.
CLEAN_CHAIN = [{"pid": 4120, "argv": "zsh"}, {"pid": 4100, "argv": "terminal"}]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated state/config dirs with fake peer CLIs wired in."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("AGENT_BUS_DB", raising=False)
    monkeypatch.delenv("AGENT_BUS_CONFIG", raising=False)
    monkeypatch.delenv("REX_SESSION", raising=False)
    monkeypatch.delenv("REX_BLOCK", raising=False)
    monkeypatch.delenv("AGENT_BUS_PEER", raising=False)
    # agy reads its config from $HOME/.gemini/config, never AGY_CONFIG_DIR (#286): a scratch
    # HOME keeps the owner's own MCP servers out of the Antigravity isolation check.
    (tmp_path / "home" / ".gemini" / "config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AGY_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))  # rollout files (usage limits)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    peers = {}
    for agent in cfg.AGENTS:
        script = bindir / f"fake-{agent}"
        script.write_text(f"#!/bin/sh\nFAKE_AGENT={agent} exec {sys.executable} {FAKE} \"$@\"\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        peers[agent] = {"command": str(script)}
    repo = tmp_path / "repo"
    repo.mkdir()
    conf = tmp_path / "config" / "agent-bus" / "config.json"
    conf.parent.mkdir(parents=True)
    conf.write_text(json.dumps({"peers": peers, "repos": [str(repo)], "initiator_grace_s": 3,
                                "turn_timeout_s": 60}))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake.log"))
    # The detached auto-resume waiter: recorded, never started by tests.
    from agent_bus import autoresume
    waiters = []
    monkeypatch.setattr(autoresume, "spawn_waiter", lambda: waiters.append(1))
    # Likewise the pull request push watcher's loop (tests' commands run from a clean terminal,
    # so any of them may start it again, #224).
    from agent_bus import prwatch
    watch_loops = []
    monkeypatch.setattr(prwatch, "spawn_loop", lambda bus: watch_loops.append(1))
    bus = Bus()
    yield {"waiters": waiters, "tmp": tmp_path, "bus": bus, "repo": repo, "log": tmp_path / "fake.log",
           "watch_loops": watch_loops, "agy": tmp_path / "home" / ".gemini" / "config"}
    bus.close()


@pytest.fixture
def no_spawn(monkeypatch):
    """Record dispatched jobs instead of spawning detached workers."""
    spawned = []
    from agent_bus import worker
    monkeypatch.setattr(worker, "spawn", lambda jid: spawned.append(jid) or 0)
    return spawned


@pytest.fixture
def unchecked_commits(monkeypatch):
    """request_review's up-front commit check (#73) gets no definite answer, so a full id the
    repo doesn't have is accepted: tests of the worker's own missing-commit backstop (#42),
    which still catches a commit that is gone by the time the review runs."""
    from agent_bus import worker
    monkeypatch.setattr(worker, "resolve_commit", lambda repo, tools, rev: ("unknown", []))
    monkeypatch.setattr(worker, "is_ancestor", lambda repo, tools, base, head: None)
