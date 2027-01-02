"""#319: a command turn's ``review_path`` directories are already first on its commands' PATH, so
a reviewer runs a targeted test as it is (`pytest -v tests/test_x.py::test_name`), with no prefix to copy.
Codex looks up its sandbox launcher (bwrap) on the commands' PATH before confinement (a decoy
bwrap there ran unconfined, codex 0.175.0), so that PATH starts with a directory of agent-bus's
holding only a copy of the bwrap agent-bus picks (t-154bd2, #320; from its config or a fixed place,
never the PATH, #378: test_bwrap_lookup_378.py).  Where Codex uses no bwrap (macOS), the turn gets
#307's prefix (test_review_path_307.py)."""
import os
import tomllib
from pathlib import Path

import pytest

from agent_bus import broker, launcher, peers, prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.peers import CodexAdapter, bwrap_guard
from agent_bus.service import Service
from agent_bus.worker import Worker, example_command

from test_peer_commands import flag_values, opt_in, run_review
from test_read_repos import calls
from test_review_rounds import git_repo

ROOT = Path(__file__).resolve().parent.parent


def executable(path: Path, text: str = "#!/bin/sh\nexit 0\n") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


def elf(path: Path) -> str:
    """An executable that starts like an ELF binary (never run: the CLI here is a fake)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF\x02\x01\x01" + bytes(57))
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def host_bwrap(env, monkeypatch):
    """The system's bwrap, in the one fixed place agent-bus looks: the one a guard pins."""
    real = elf(env["tmp"] / "host-bin" / "bwrap")
    monkeypatch.setattr(launcher, "FIXED", (real,))
    return real


def same(a: str, b: str) -> bool:
    """``a`` is a regular file (not a link) with ``b``'s content."""
    return not os.path.islink(a) and Path(a).read_bytes() == Path(b).read_bytes()


def tools(env, name="venv", runner=True):
    d = env["tmp"] / name / "bin"
    d.mkdir(parents=True)
    if runner:
        executable(d / "pytest")
    return str(d)


def policy_path(argv: list[str]) -> str | None:
    """The PATH in the turn's shell_environment_policy.set, if any."""
    for v in flag_values(argv, "-c"):
        if v.startswith("shell_environment_policy.set="):
            return tomllib.loads("t=" + v.split("=", 1)[1])["t"].get("PATH")
    return None


def test_a_command_turn_gets_the_directories_on_its_commands_path(env, no_spawn, monkeypatch, host_bwrap):
    d = tools(env)
    opt_in(env, review_path=[d])
    tid, by = run_review(env, monkeypatch)
    codex, claude = by["codex"], by["claude"]
    block = prompts.FIRST_COPY_COMMANDS.format(brokered="", path=codex["cwd"], network=prompts.PEER_COMMANDS_NET,
                                               adhoc=prompts.FIRST_ADHOC.format(rm=prompts.ADHOC_NO_RM),
                                               output=prompts.FIRST_OUTPUT.format(file="<path>"),
                                               tools=prompts.COMMANDS_TOOLS.format(example="pytest -v tests/test_x.py::test_name"))
    assert block in codex["prompt"] and " PATH=" not in codex["prompt"]
    path = policy_path(codex["argv"])
    assert path is not None
    # No system or user bashrc resets it: bash applies its sshd rule only as the first shell level.
    policy = [v for v in flag_values(codex["argv"], "-c") if v.startswith("shell_environment_policy.set=")][0]
    assert tomllib.loads("t=" + policy.split("=", 1)[1])["t"]["SHLVL"] == "1"
    guard, first, *rest = path.split(os.pathsep)
    # The pinned launcher first, then the review directories, then the CLI's own PATH.
    assert first == os.path.realpath(d) and rest == list(dict.fromkeys(e for e in os.environ["PATH"].split(os.pathsep) if os.path.isabs(e)))
    assert str(Path(host_bwrap).parent) not in rest  # found in its fixed place, not on the PATH
    assert os.listdir(guard) == ["bwrap"] and same(os.path.join(guard, "bwrap"), host_bwrap)
    assert guard.startswith(str(snapshot.work_root()) + os.sep)
    # Out of the commands' reach: the work root is masked whole.
    assert any(guard.startswith(m.rstrip(os.sep) + os.sep) for m in peers.credential_paths())
    # A read-only reviewer is told nothing about it, and its commands' PATH isn't set.
    assert "test tools" not in claude["prompt"] and d not in " ".join(claude["argv"])


def test_a_resumed_pass_gets_the_short_form(env, no_spawn, monkeypatch, host_bwrap):
    d = tools(env, runner=False)
    opt_in(env, review_path=[d])
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    c = calls(env)[-1]
    assert "resume" in c["argv"]
    brief = prompts.FOLLOWUP_COPY_COMMANDS.format(path=c["cwd"],
        network=prompts.PEER_COMMANDS_NET_BRIEF,
        tools=prompts.COMMANDS_TOOLS_BRIEF.format(example="<test runner> <one test file>"))
    assert brief in c["prompt"] and " PATH=" not in c["prompt"]
    assert policy_path(c["argv"]).split(os.pathsep)[1] == os.path.realpath(d)


def test_the_example_is_pytest_s_only_when_a_directory_has_one(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    assert example_command([str(a)]) == "<test runner> <one test file>"
    executable(b / "pytest")
    assert example_command([str(a), str(b)]) == "pytest -v tests/test_x.py::test_name"


def test_the_guard_is_a_copy_made_once_and_never_changed(env, host_bwrap):
    path = host_bwrap
    g = bwrap_guard(path)
    assert g is not None and bwrap_guard(path) == g and same(os.path.join(g, "bwrap"), host_bwrap)
    # The original removed (a garbage collection, codex-5 of #320): the guard still holds it.
    os.rename(host_bwrap, host_bwrap + ".gone")
    assert same(os.path.join(g, "bwrap"), host_bwrap + ".gone") and os.access(os.path.join(g, "bwrap"), os.X_OK)
    os.rename(host_bwrap + ".gone", host_bwrap)
    # Tampered with: a new guard beside it, the old one left as it is, since a turn may still be
    # using it (codex-2 of #320).
    os.chmod(g, 0o700)
    executable(Path(g) / "pytest")
    g2 = bwrap_guard(path)
    assert g2 != g and os.listdir(g2) == ["bwrap"] and same(os.path.join(g2, "bwrap"), host_bwrap)
    assert sorted(os.listdir(g)) == ["bwrap", "pytest"]
    # Another bwrap: another guard.
    other = elf(env["tmp"] / "other-bin" / "bwrap")
    Path(other).write_bytes(Path(other).read_bytes() + b"x")
    g3 = bwrap_guard(other)
    assert g3 not in (g, g2) and same(os.path.join(g3, "bwrap"), other)
    # A link to it is followed: the guard holds the real file.
    link = env["tmp"] / "link-bin"
    link.mkdir()
    os.symlink(host_bwrap, link / "bwrap")
    assert same(os.path.join(bwrap_guard(str(link / "bwrap")), "bwrap"), host_bwrap)


def test_a_setuid_or_capable_bwrap_is_not_copied(env, tmp_path, monkeypatch):
    # A copy would lose them.  The setuid case is tried on the mode bits the guard reads: a build
    # sandbox may refuse to set the bit itself.
    elf(tmp_path / "bwrap")
    real_fstat = os.fstat
    monkeypatch.setattr(peers.os, "fstat", lambda fd: os.stat_result(
        (real_fstat(fd).st_mode | 0o4000, *tuple(real_fstat(fd))[1:])))
    assert bwrap_guard(str(tmp_path / "bwrap")) is None
    monkeypatch.setattr(peers.os, "fstat", real_fstat)
    monkeypatch.setattr(peers, "_has_caps", lambda path: True)
    assert bwrap_guard(str(tmp_path / "bwrap")) is None
    monkeypatch.setattr(peers, "_has_caps", lambda path: False)
    assert bwrap_guard(str(tmp_path / "bwrap")) is not None


def test_a_copy_that_cant_run_where_it_is_is_no_guard(env, host_bwrap, monkeypatch):
    # A noexec work root (codex-7 of #320): codex would skip the copy and look further down.
    path = host_bwrap
    real_access = os.access
    monkeypatch.setattr(peers.os, "access", lambda p, mode, **k: False if mode == os.X_OK else real_access(p, mode))
    assert bwrap_guard(path) is None
    monkeypatch.setattr(peers.os, "access", real_access)
    real_statvfs = os.statvfs

    class NoExec:
        def __init__(self, p):
            self.f_flag = real_statvfs(p).f_flag | peers.ST_NOEXEC

    monkeypatch.setattr(peers.os, "statvfs", NoExec)
    assert bwrap_guard(path) is None
    monkeypatch.setattr(peers.os, "statvfs", real_statvfs)
    assert bwrap_guard(path) is not None


def test_a_directory_holding_a_bwrap_doesnt_change_the_launcher(env, no_spawn, monkeypatch, host_bwrap):
    # The guard comes first and its copy can't go away during the turn (codex-5 of #320), so a
    # bwrap in a review directory is never the one codex finds.
    d = tools(env)
    executable(Path(d) / "bwrap", "#!/bin/sh\necho decoy\n")
    opt_in(env, review_path=[d])
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    guard, first, *_ = policy_path(by["codex"]["argv"]).split(os.pathsep)
    assert first == os.path.realpath(d) and same(os.path.join(guard, "bwrap"), host_bwrap)


def test_a_bwrap_that_is_a_script_is_not_pinned(env, tmp_path):
    # Its interpreter, or a helper it runs by name, would be looked up on the review directories
    # before confinement (codex-1 of #320).
    executable(tmp_path / "bwrap", "#!/usr/bin/env bash\nexec /usr/bin/bwrap \"$@\"\n")
    assert bwrap_guard(str(tmp_path / "bwrap")) is None


def test_the_prompt_and_the_turn_use_one_path(env, no_spawn, monkeypatch, host_bwrap):
    # The plan is made once (codex-4 of #320): the turn's PATH is the one the prompt was made for,
    # even if the guard couldn't be made again by then.
    d = tools(env)
    opt_in(env, review_path=[d])
    made = []
    real = CodexAdapter.commands_path

    def once(self, dirs):
        made.append(dirs)
        return real(self, dirs) if len(made) == 1 else None

    monkeypatch.setattr(CodexAdapter, "commands_path", once)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert len(made) == 1 and " PATH=" not in by["codex"]["prompt"]
    assert policy_path(by["codex"]["argv"]).split(os.pathsep)[1] == os.path.realpath(d)


def test_an_agy_prompt_names_only_the_directories_the_broker_binds(env, no_spawn, monkeypatch):
    # The broker leaves out a directory that holds a path commands can't read (here the config),
    # which review_dirs keeps (codex-3 of #320): its pytest isn't the example.
    from test_agy_commands_17 import offline, run_review as run_agy
    good = tools(env, "good", runner=False)
    executable(env["tmp"] / "pytest")
    opt_in(env, review_path=[str(env["tmp"]), good])
    offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    _, by = run_agy(env, monkeypatch, reviewers=("antigravity",))
    p = by["antigravity"]["argv"][-1]
    assert prompts.COMMANDS_TOOLS.format(example="<test runner> <one test file>") in p and " PATH=" not in p


def test_no_bwrap_no_path(env, monkeypatch, tmp_path):
    assert bwrap_guard(str(tmp_path / "bwrap")) is None
    monkeypatch.setattr(launcher, "FIXED", (str(tmp_path / "bwrap"),))
    from agent_bus.config import Config
    assert CodexAdapter(Config.load(), participant="codex").commands_path([str(tmp_path)]) is None


def test_commands_path_drops_relative_and_empty_entries_and_repeats(env, monkeypatch, host_bwrap, tmp_path):
    from agent_bus.config import Config
    monkeypatch.setenv("PATH", f"rel/bin{os.pathsep}{os.pathsep}{os.environ['PATH']}{os.pathsep}{tmp_path}")
    out = CodexAdapter(Config.load(), participant="codex").commands_path([str(tmp_path)]).split(os.pathsep)
    assert "rel/bin" not in out and "" not in out and out.count(str(tmp_path)) == 1 and out[1] == str(tmp_path)
    # Without directories too (#378): the guard is first on every command turn's PATH.
    bare = CodexAdapter(Config.load(), participant="codex").commands_path([]).split(os.pathsep)
    assert bare[0] == out[0] and os.listdir(bare[0]) == ["bwrap"] and str(tmp_path) in bare[1:]


def test_a_brokered_turn_puts_the_directories_first(tmp_path):
    host = tmp_path / "host"
    review = tmp_path / "review"
    host.mkdir()
    review.mkdir()
    path, bind = broker.sandbox_path(f"{host}{os.pathsep}/usr/bin", [str(review)], [])
    assert path.split(os.pathsep)[:2] == [str(review), str(host)]


def test_this_repo_s_tests_import_the_copy_s_code():
    conf = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert conf["tool"]["pytest"]["ini_options"]["pythonpath"] == ["src"]
