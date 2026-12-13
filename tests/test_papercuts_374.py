"""#374: reviewer papercuts on command turns.  The commands' TMPDIR, TMP and TEMP are a directory
inside the review copy, for Codex's commands and the broker's alike (codex in t-5d6e6a and
t-42ecc3: a test's subprocess found "No usable temporary directory"), with nothing more writable
than the copy; and a first pass has one example of an ad hoc check (codex in t-6e9285 and
t-2837e6)."""
import os
import shutil
import subprocess
import sys
import tomllib

import pytest

from agent_bus import broker, prompts, snapshot
from agent_bus.peers import PEER_SHELL_STARTUP, PEER_TMP_ENV

from test_agy_commands_17 import _bwrap_works, grant, spec_env
from test_first_top_343 import block, command_turn
from test_peer_commands import codex_argv, filesystem, flag_values
from test_review_path_on_path_319 import host_bwrap  # noqa: F401

TMP_VARS = ("TMPDIR", "TMP", "TEMP")


def work_copy(env, name="t-374", **files):
    src = env["tmp"] / f"snap-{name}"
    src.mkdir()
    (src / "f.txt").write_text("x")
    for k, v in files.items():
        (src / k).write_text(v)
    return snapshot.work_copy(snapshot.Snapshot(head="h", path=str(src), mode="full"), name)


def env_set(argv) -> dict:
    table = next(c for c in flag_values(argv, "-c") if c.startswith("shell_environment_policy.set="))
    return tomllib.loads("e = " + table.split("=", 1)[1])["e"]


def test_a_work_copy_has_a_temporary_directory_of_its_own(env):
    copy = work_copy(env)
    tmp = os.path.join(copy, snapshot.tmp_names(copy)[0])
    assert os.path.isdir(tmp) and not os.path.islink(tmp) and os.stat(tmp).st_mode & 0o777 == 0o700
    assert snapshot.copy_tmp(copy) == tmp == snapshot.copy_tmp(copy, make=False)
    # Made again when a command removed it, unless only asked where it is.
    os.rmdir(tmp)
    assert snapshot.copy_tmp(copy, make=False) is None and not os.path.lexists(tmp)
    assert snapshot.copy_tmp(copy) == tmp and os.path.isdir(tmp)
    assert snapshot.remove(snapshot.Path(copy)) and snapshot.copy_tmp(copy) is None  # no copy: none


def test_a_file_or_link_of_that_name_is_never_the_temporary_directory(env, tmp_path):
    # A file a command put in its place: the next name.
    copy = work_copy(env, "t-374b")
    first, second = (os.path.join(copy, n) for n in snapshot.tmp_names(copy)[:2])
    os.rmdir(first)
    with open(first, "w") as f:
        f.write("mine")
    assert snapshot.copy_tmp(copy) == second == snapshot.copy_tmp(copy, make=False) and os.path.isdir(second)
    assert open(first).read() == "mine"
    # A link a command put there, to a directory outside the copy: not followed, nothing made there.
    copy = work_copy(env, "t-374c")
    first, second = (os.path.join(copy, n) for n in snapshot.tmp_names(copy)[:2])
    os.rmdir(first)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, first)
    for make in (True, False):
        got = snapshot.copy_tmp(copy, make=make)
        assert got == second and os.path.realpath(got).startswith(copy + os.sep)
    assert os.listdir(outside) == []


def test_codex_commands_get_the_copys_temporary_directory_and_no_wider_grant(env):
    copy = work_copy(env, "t-374d")
    tmp = os.path.join(copy, snapshot.tmp_names(copy)[0])
    for network in (False, True):
        a = codex_argv(env, {"copy": copy, "network": network, "tag": "j-1"}, args=[])
        got = env_set(a)
        # Under agent-bus's own name, for its startup file to export in the confined shell, with
        # network off too.  Never as TMPDIR itself: codex's sandbox launcher would keep its mount
        # registry there, in the commands' reach.
        assert got[PEER_TMP_ENV] == tmp and not any(k in got for k in TMP_VARS)
        assert got["BASH_ENV"] == str(PEER_SHELL_STARTUP) and got["ZDOTDIR"] == str(PEER_SHELL_STARTUP.parent)
        # Still only the copy is writable: the directory is inside it.
        fs = filesystem(flag_values(a, "-c"))
        assert [k for k, v in fs.items() if v == "write"] == [copy] and tmp.startswith(copy + os.sep)
    # Building the arguments makes nothing: a copy without the directory gets none, and with
    # network off no startup file, as before.
    os.rmdir(tmp)
    got = env_set(codex_argv(env, {"copy": copy, "network": False}, args=[]))
    assert PEER_TMP_ENV not in got and got["BASH_ENV"] == "" and not os.path.lexists(tmp)
    # A configured arg can't point it elsewhere (ours is the only shell environment).
    os.mkdir(tmp)
    a = codex_argv(env, {"copy": copy, "network": False},
                   args=["-c", 'shell_environment_policy.set={TMPDIR="/tmp", AGENT_BUS_TMPDIR="/tmp"}'])
    assert env_set(a)[PEER_TMP_ENV] == tmp and len([c for c in flag_values(a, "-c") if "TMPDIR" in c]) == 1


def shells():
    for shell, var, value in (("bash", "BASH_ENV", str(PEER_SHELL_STARTUP)), ("zsh", "ZDOTDIR", str(PEER_SHELL_STARTUP.parent))):
        exe = shutil.which(shell)
        if exe:
            yield shell, exe, {"PATH": os.environ["PATH"], var: value}


def test_the_startup_file_exports_it_in_the_commands_shell(tmp_path):
    tmp = tmp_path / "copy" / snapshot.tmp_names("copy")[0]
    (tmp_path / "copy").mkdir()
    show = 'printf "%s|%s|%s|%s\n" "$TMPDIR" "$TMP" "$TEMP" "${AGENT_BUS_TMPDIR-unset}"'
    ran = []
    for shell, exe, base in shells():
        ran.append(shell)
        run = lambda cmd, **more: subprocess.run([exe, "-c", cmd], capture_output=True, text=True,  # noqa: E731
                                                 env={**base, "TMPDIR": "/nonexistent-tmp", **more})
        # Without the name (a turn with no such directory): TMPDIR as it was.
        assert run(show).stdout == "/nonexistent-tmp|||unset\n", shell
        # With it: all three, in the shell and in a process it starts (made again if it is gone);
        # a here-document works (zsh writes one under TMPPREFIX).
        r = run(show + f"; {sys.executable} -c 'import tempfile; print(tempfile.mkstemp()[1])'; cat <<EOF\nhere\nEOF",
                AGENT_BUS_TMPDIR=str(tmp))
        lines = r.stdout.splitlines()
        assert lines[0] == f"{tmp}|{tmp}|{tmp}|unset" and lines[1].startswith(f"{tmp}{os.sep}") and lines[2] == "here", \
            (shell, r.stdout, r.stderr)
        assert tmp.is_dir() and tmp.stat().st_mode & 0o777 == 0o700
        # A shell the command starts with a TMPDIR of its own (a test's) keeps it.
        inner = f"TMPDIR=/mine {exe} -c 'echo $TMPDIR'"
        assert run(inner, AGENT_BUS_TMPDIR=str(tmp)).stdout == "/mine\n", shell
        shutil.rmtree(tmp)
    assert "bash" in ran or sys.platform == "darwin" or not shutil.which("bash")


def test_a_change_workspace_gets_no_temporary_directory_in_it(env, tmp_path):
    # Every file in a change workspace is the change.
    ws = work_copy(env, "t-374e")
    a = codex_argv(env, {"copy": ws, "network": False, "tag": "j-1", "writable": True}, args=[])
    assert not any(k in env_set(a) for k in (*TMP_VARS, PEER_TMP_ENV))


def test_the_brokers_commands_get_the_copys_temporary_directory(env):
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    tmp = os.path.join(copy, snapshot.tmp_names(copy)[0])
    assert not os.path.lexists(tmp)
    got = broker.command_env(spec, "/usr/bin:/bin", "/home/x")
    assert [got[k] for k in TMP_VARS] == [tmp] * 3 and os.path.isdir(tmp)
    # A copy that can't hold one (every name taken by a file): the sandbox's own /tmp, as before.
    os.rmdir(tmp)
    for name in snapshot.tmp_names(copy):
        open(os.path.join(copy, name), "w").close()
    assert [broker.command_env(spec, "/usr/bin:/bin", "/home/x")[k] for k in TMP_VARS] == ["/tmp"] * 3


@pytest.mark.usefixtures("real_bwrap")
@pytest.mark.skipif(sys.platform != "linux" or not _bwrap_works(), reason="needs bwrap with user namespaces (Linux)")
def test_live_a_commands_child_process_finds_its_temporary_directory_in_the_copy(env):
    copy, path = grant()
    spec = broker.load_spec(spec_env(path))
    tmp = os.path.join(copy, snapshot.tmp_names(copy)[0])
    # A child process (the papercut's failing case) inherits it; a file there lasts between calls.
    child = "import tempfile; f = tempfile.NamedTemporaryFile(delete=False, suffix='.keep'); print(f.name)"
    r = broker.run(spec, f"echo $TMPDIR $TMP $TEMP; {sys.executable} -c \"import subprocess, sys; "
                         f"subprocess.run([sys.executable, '-c', \\\"{child}\\\"], check=True)\"; mktemp", 30)
    assert r.exit_code == 0, r.output
    lines = r.output.split()
    assert lines[:3] == [tmp] * 3 and all(x.startswith(tmp + os.sep) for x in lines[3:]) and len(lines) == 5
    r = broker.run(spec, "ls $TMPDIR | wc -l; rm -r $TMPDIR", 20)
    assert r.exit_code == 0 and r.output.strip() == "2", r.output
    # Removed by a command: there again for the next one.
    r = broker.run(spec, "mktemp", 20)
    assert r.exit_code == 0 and r.output.strip().startswith(tmp + os.sep), r.output


ADHOC = prompts.FIRST_ADHOC.format(rm="")


def test_a_first_pass_has_one_ad_hoc_check_example(env, no_spawn, monkeypatch, host_bwrap):  # noqa: F811
    assert '> "$TMPDIR/c.py" && PYTHONPATH=src python3 "$TMPDIR/c.py"' in ADHOC and "tempfile" in ADHOC
    assert max(len(line) for line in (ADHOC + prompts.ADHOC_NO_RM).splitlines()) <= 110
    c, p = command_turn(env, monkeypatch, "codex")
    top = block(p)
    # Codex's own policy refuses rm (#289), so its example says to leave the file.
    assert ADHOC + prompts.ADHOC_NO_RM + "\n- Output:" in top and p.count("- Ad hoc check:") == 1
    assert top.index("- Commands: only targeted checks") < top.index("- Ad hoc check:")
    # The turn itself has what the prompt says: its commands' TMPDIR is in its copy.
    assert env_set(c["argv"])[PEER_TMP_ENV] == os.path.join(c["cwd"], snapshot.tmp_names(c["cwd"])[0])
    env["log"].unlink()
    # The broker's sh runs rm: no such note for a brokered reviewer.
    for agent in ("claude", "antigravity"):
        _, p = command_turn(env, monkeypatch, agent)
        assert ADHOC + "\n- PATH:" in block(p) and "`rm` is refused" not in p and p.count("- Ad hoc check:") == 1
        env["log"].unlink()


def test_the_example_runs_as_written(tmp_path):
    line = ADHOC.splitlines()[-1].strip()
    assert line.startswith("printf 'import pkg\\nassert pkg.f(2) == 4\\n' > ") and len(ADHOC.splitlines()) == 4
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "pkg.py").write_text("def f(x):\n    return x * 2\n")
    (tmp_path / "t").mkdir()
    r = subprocess.run(["sh", "-c", line], cwd=tmp_path, capture_output=True, text=True,
                       env={"PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"],
                            "TMPDIR": str(tmp_path / "t")})
    assert r.returncode == 0 and (tmp_path / "t" / "c.py").read_text() == "import pkg\nassert pkg.f(2) == 4\n", r.stderr


def test_a_read_only_turn_has_no_ad_hoc_example(env, no_spawn, monkeypatch):
    from test_claude_commands_17 import run_review
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    p = by["codex"].get("prompt") or by["codex"]["argv"][-1]
    assert "Ad hoc check" not in p and "TMPDIR" not in p
