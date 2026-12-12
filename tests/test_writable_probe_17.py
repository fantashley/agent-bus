"""#17 stage 2: the writable-participant probe runs with a plain interpreter, and its committer
prototype (``commit_workspace``, what docs/design/writable-participants.md proposes agent-bus do)
commits a workspace without running or reading anything from it."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROBES = Path(__file__).resolve().parents[1] / "docs" / "probes"
pytestmark = [
    pytest.mark.skipif(not PROBES.is_dir(), reason="docs/probes isn't in this source tree"),
    pytest.mark.skipif(sys.platform != "linux", reason="the writable probe is Linux-only"),
]
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def _probe():
    sys.path.insert(0, str(PROBES))
    try:
        spec = importlib.util.spec_from_file_location("codex_writable_probe", PROBES / "codex_writable_probe.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(PROBES))


def test_probe_runs_with_a_plain_interpreter_and_is_listed():
    out = subprocess.run([sys.executable, "-I", "-S", str(PROBES / "codex_writable_probe.py"), "--help"],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "--keep" in out.stdout
    assert "python3 docs/probes/codex_writable_probe.py" in (PROBES / "README.md").read_text()


@pytest.fixture
def repo_ws(tmp_path):
    """A repository with one commit, and a workspace: a plain-file copy of it with edits."""
    repo, ws = tmp_path / "repo", tmp_path / "ws"
    subprocess.run([*GIT, "init", "-q", str(repo)], check=True)
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "README.md").write_text("hi\n")
    (repo / "d").mkdir()
    (repo / "d" / "gone.txt").write_text("x\n")
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "base"], check=True)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    ws.mkdir()
    (ws / ".gitignore").write_text("__pycache__/\n")
    (ws / "README.md").write_text("hi\nmore\n")
    (ws / "new.sh").write_text("echo\n")
    (ws / "new.sh").chmod(0o755)
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "x.pyc").write_text("z")
    (ws / "link").symlink_to("README.md")
    (ws / ".gitattributes").write_text("* filter=probe\n*.txt text\n")
    (ws / "crlf.txt").write_bytes(b"a\r\nb\r\n")  # `text` would store it as LF
    return repo, ws, base


def _tree(repo, commit):
    out = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", commit], capture_output=True, text=True).stdout
    return {line.split("\t", 1)[1]: line.split()[0] for line in out.splitlines()}


def test_commit_takes_the_workspace_bytes_and_runs_nothing_the_repo_configures(repo_ws, tmp_path):
    """The repository's own fsmonitor, hooks and the clean filter `.gitattributes` names would
    each touch ``ran``; the committer runs none of them."""
    repo, ws, base = repo_ws
    probe = _probe()
    ran = tmp_path / "ran"
    for key, value in (("core.fsmonitor", f"touch {ran}"), ("filter.probe.clean", f"touch {ran}; cat"),
                       ("filter.probe.process", f"touch {ran}")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    for hook in ("reference-transaction", "pre-commit", "post-commit", "post-index-change"):
        (repo / ".git" / "hooks" / hook).write_text(f"#!/bin/sh\ntouch {ran}\n")
        (repo / ".git" / "hooks" / hook).chmod(0o755)
    commit, problems = probe.commit_workspace(str(repo), base, str(ws), "refs/agent-bus/t-x/1", "m")
    assert problems == [] and commit
    tree = _tree(repo, commit)
    assert tree == {".gitattributes": "100644", ".gitignore": "100644", "README.md": "100644", "link": "120000",
                    "crlf.txt": "100644", "new.sh": "100755"}  # d/gone.txt deleted, __pycache__ ignored
    blob = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{commit}:crlf.txt"],
                          capture_output=True).stdout
    assert blob == b"a\r\nb\r\n"
    assert not ran.exists()
    parents = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%P", commit], capture_output=True,
                             text=True).stdout.split()
    assert parents == [base]
    assert probe._read_nofollow(str(ws), "link") is None  # a link is never read through
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert head == base  # the user's branch and working copy are untouched


def test_hostile_workspace_is_refused_naming_each_problem(repo_ws):
    repo, ws, base = repo_ws
    probe = _probe()
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("[core]\n\tfsmonitor = touch /nonexistent\n")
    (ws / "out").symlink_to("/etc/passwd")
    (ws / "up").symlink_to("../elsewhere")
    (ws / "self").symlink_to(".")  # inside; but through it, a link written inside resolves outside
    (ws / "chain").symlink_to("self/self/../..")
    os.link(ws / "README.md", ws / "hl")
    os.mkfifo(ws / "fifo")
    commit, problems = probe.commit_workspace(str(repo), base, str(ws), "refs/agent-bus/t-x/1", "m")
    assert commit is None
    assert sorted(problems) == sorted([".git: VCS metadata", "out: symlink out of the workspace",
                                       "up: symlink out of the workspace", "chain: symlink out of the workspace",
                                       "README.md: hardlink", "hl: hardlink",
                                       "fifo: special file"])
    refs = subprocess.run(["git", "-C", str(repo), "for-each-ref", "refs/agent-bus/"], capture_output=True,
                          text=True).stdout
    assert refs == ""


def test_ref_is_agent_bus_only_and_never_moved(repo_ws):
    repo, ws, base = repo_ws
    probe = _probe()
    assert probe.commit_workspace(str(repo), base, str(ws), "refs/heads/main", "m") == (
        None, ["refs/heads/main: not an agent-bus ref"])
    commit, _ = probe.commit_workspace(str(repo), base, str(ws), "refs/agent-bus/t-x/1", "m")
    (ws / "README.md").write_text("changed again\n")
    with pytest.raises(RuntimeError):
        probe.commit_workspace(str(repo), base, str(ws), "refs/agent-bus/t-x/1", "m")
    now = subprocess.run(["git", "-C", str(repo), "rev-parse", "refs/agent-bus/t-x/1"], capture_output=True,
                         text=True).stdout.strip()
    assert now == commit
