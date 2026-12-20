"""search_head (t-29d3ba, P2): a search of a review's pinned head for a reviewer whose CLI offers
none (Antigravity).  It reads git's objects of the granted commit and nothing else, takes literal
text and a plain path only, is capped, and is authorized by a grant the worker writes per turn and
revokes when the turn ends."""
import asyncio
import json
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from agent_bus import broker, headbuild, headsearch, mcp_server, snapshot
from agent_bus import config as cfg

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@localhost", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost"}


def git(repo, *argv):
    return subprocess.run(["git", *argv], cwd=repo, env={**os.environ, **GIT_ENV}, check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo, files):
    """Commit ``files`` (path -> text, a Path for a symlink to it, None to delete): the commit's id."""
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        git(repo, "init", "-q")
    for name, text in files.items():
        f = repo / name
        if text is None:
            f.unlink()
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, Path):
            os.symlink(text, f)
        elif isinstance(text, bytes):
            f.write_bytes(text)
        else:
            f.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c", "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def pinned(env, tmp_path):
    """A repository with an earlier commit, the granted head and a newer one, a dirty working
    tree, and a secret outside it that a tracked symlink points at."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE-SECRET\n")
    repo = tmp_path / "pinned"
    commit(repo, {"old.txt": "EARLIER-MARK\n"})
    head = commit(repo, {"old.txt": None, "a.txt": "alpha HEAD-MARK one\nbeta\n", "src/deep/b c.py": "x = 'HEAD-MARK'\n",
                         "src/other.txt": "nothing\n", "link": outside / "secret.txt",
                         "dirlink": outside, "bin.dat": b"\0HEAD-MARK\n", "-e.txt": "HEAD-MARK dash\n",
                         "tracked.txt": "tracked\n"})
    commit(repo, {"new.txt": "NEWER-MARK\n", "a.txt": "alpha\n"})
    (repo / "untracked.txt").write_text("DIRTY-MARK\n")
    (repo / "tracked.txt").write_text("tracked DIRTY-MARK\n")
    (repo / "staged.txt").write_text("DIRTY-MARK\n")
    git(repo, "add", "staged.txt")
    store, why = headsearch.unavailable(str(repo), head)
    assert why is None and store == os.path.realpath(repo / ".git")
    return {"repo": repo, "head": head, "store": store, "outside": outside}


def grant(pinned, tag="tag-1", deadline=None, head=None, thread="t-abc123"):
    return headsearch.write_grant(thread, tag, pinned["store"], head or pinned["head"],
                                  time.time() + 300 if deadline is None else deadline)


def genv(path, tag="tag-1"):
    return {headsearch.SPEC_ENV: path, "AGENT_BUS_PEER": tag}


def call(pinned, mode, query, path=None, max_hits=100, spec=None):
    return headsearch.call(mode, query, path, max_hits, env=genv(spec or grant(pinned)))


def paths(result):
    return [h["path"] for h in result["hits"]]


# ------------------------------------------------------------------ what it finds

def test_grep_finds_literal_text_in_the_granted_commit_only(pinned):
    r = call(pinned, "grep", "HEAD-MARK")
    assert r["status"] == "complete" and r["mode"] == "grep" and r["count"] == 3 and r["calls_left"] == 19
    assert r["hits"] == [{"path": "-e.txt", "line": 1, "text": "HEAD-MARK dash"},
                         {"path": "a.txt", "line": 1, "text": "alpha HEAD-MARK one"},
                         {"path": "src/deep/b c.py", "line": 1, "text": "x = 'HEAD-MARK'"}]
    # Case-sensitive and literal: no regular expression, and a leading dash is text.
    assert call(pinned, "grep", "head-mark")["hits"] == []
    assert call(pinned, "grep", "HEAD.MARK")["hits"] == []
    assert paths(call(pinned, "grep", "-e")) == [] and paths(call(pinned, "grep", "= 'HEAD")) == ["src/deep/b c.py"]
    # Nothing of an earlier or a newer commit, the index, the working tree, or outside.
    for absent in ("EARLIER-MARK", "NEWER-MARK", "DIRTY-MARK", "OUTSIDE-SECRET"):
        r = call(pinned, "grep", absent)
        assert r["status"] == "complete" and r["hits"] == [] and "no match" in r["note"], absent
        assert call(pinned, "files", absent)["hits"] == []


def test_files_finds_tracked_paths_by_a_literal_part(pinned):
    r = call(pinned, "files", ".py")
    assert r["status"] == "complete" and r["hits"] == [{"path": "src/deep/b c.py"}]
    assert paths(call(pinned, "files", "src/")) == ["src/deep/b c.py", "src/other.txt"]
    assert paths(call(pinned, "files", "*")) == [] and paths(call(pinned, "files", "SRC")) == []
    # A file only an earlier or a newer commit has, an untracked one and a staged one aren't tracked there.
    for name in ("old.txt", "new.txt", "untracked.txt", "staged.txt"):
        assert call(pinned, "files", name)["hits"] == []


def test_path_limits_either_mode_to_a_file_or_directory(pinned):
    assert paths(call(pinned, "grep", "HEAD-MARK", path="src")) == ["src/deep/b c.py"]
    assert paths(call(pinned, "grep", "HEAD-MARK", path="./src/deep/")) == ["src/deep/b c.py"]
    assert paths(call(pinned, "grep", "HEAD-MARK", path="a.txt")) == ["a.txt"]
    assert paths(call(pinned, "grep", "HEAD-MARK", path="sr")) == []  # a path, not a prefix of a name
    assert paths(call(pinned, "grep", "HEAD-MARK", path="src/*")) == []  # nor a glob
    assert paths(call(pinned, "files", "txt", path="src")) == ["src/other.txt"]
    assert paths(call(pinned, "files", "b c", path="src/deep/b c.py")) == ["src/deep/b c.py"]
    assert paths(call(pinned, "files", "txt", path="sr")) == []
    for whole in ("", ".", "./"):
        assert len(call(pinned, "grep", "HEAD-MARK", path=whole)["hits"]) == 3
    r = call(pinned, "grep", "HEAD-MARK", path="src/other.txt")
    assert r["status"] == "complete" and r["hits"] == [] and "under src/other.txt" in r["note"]


def test_symlinks_submodules_and_binary_files_are_skipped(pinned, tmp_path):
    # The link's own text (its target's path) isn't searched, its target isn't read, and neither
    # link is listed or followed as a directory.
    assert call(pinned, "grep", "secret", path="link")["hits"] == []
    assert call(pinned, "grep", "outside")["hits"] == []
    assert call(pinned, "grep", "OUTSIDE-SECRET", path="dirlink")["hits"] == []
    assert call(pinned, "files", "link")["hits"] == []
    assert call(pinned, "files", "secret", path="dirlink")["hits"] == []
    assert "bin.dat" not in paths(call(pinned, "grep", "HEAD-MARK"))
    # A submodule entry is no file either.
    sub = tmp_path / "sub"
    commit(sub, {"inner.txt": "HEAD-MARK inner\n"})
    repo = pinned["repo"]
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendored")
    head = commit(repo, {})
    spec = grant(pinned, head=head)
    assert headsearch.call("files", "vendored", env=genv(spec))["hits"] == []
    assert headsearch.call("grep", "HEAD-MARK inner", env=genv(spec))["hits"] == []


def test_the_commits_own_attributes_decide_and_none_is_read_from_disk(pinned, tmp_path, monkeypatch):
    repo = pinned["repo"]
    head = commit(repo, {".gitattributes": "*.gen binary\n", "x.gen": "GEN-MARK\n", "y.txt": "GEN-MARK\n"})
    (repo / ".gitattributes").write_text("*.txt binary\n")  # the working tree's says otherwise
    assert paths(headsearch.call("grep", "GEN-MARK", env=genv(grant(pinned, head=head)))) == ["y.txt"]
    argv = headsearch.argv(headsearch.Grant("t", pinned["store"], head, time.time() + 60), "grep", "q", "a b")
    assert argv[-1] == ":(literal)a b" and argv[-2] == "--" and argv[-3] == head and argv[-5:-3] == ["-e", "q"]
    assert f"--attr-source={head}" in argv and f"--git-dir={pinned['store']}" in argv
    assert {"-F", "-n", "-I", "--no-textconv"} <= set(argv) and ["-c", "core.bare=true"] == argv[5:7]
    ls = headsearch.argv(headsearch.Grant("t", pinned["store"], head, time.time() + 60), "files", "q", None)
    assert ls[-5:] == ["ls-tree", "-r", "-z", "--full-tree", head, "--"][-5:] and "grep" not in ls


def test_git_runs_from_the_root_with_an_environment_of_its_own(pinned, monkeypatch):
    seen = {}
    real = subprocess.Popen

    def popen(cmd, **kw):
        if "cmd" not in seen and cmd[0] != "ps":  # git's; where there is no /proc, ps tells a start time
            seen.update(cmd=cmd, **kw)
        return real(cmd, **kw)
    spec = grant(pinned)
    monkeypatch.setattr(headsearch.subprocess, "Popen", popen)
    monkeypatch.setenv("GIT_DIR", "/somewhere/else")
    monkeypatch.setenv("GIT_WORK_TREE", str(pinned["repo"]))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "/bin/false")
    monkeypatch.setenv("GH_TOKEN", "secret")
    assert len(call(pinned, "grep", "HEAD-MARK", spec=spec)["hits"]) == 3
    assert seen["cwd"] == "/" and "--no-replace-objects" in seen["cmd"]
    env = seen["env"]
    assert "GIT_DIR" not in env and "GIT_WORK_TREE" not in env and "GH_TOKEN" not in env
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1" and env["GIT_NO_LAZY_FETCH"] == "1" and not env["GIT_EXTERNAL_DIFF"]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and set(env) - {"PATH", "HOME", "LC_ALL", "PAGER", "SSH_ASKPASS"} == {
        k for k in env if k.startswith("GIT_")}


def test_a_replacement_object_and_a_textconv_filter_are_ignored(pinned, tmp_path):
    repo = pinned["repo"]
    marker = tmp_path / "ran"
    git(repo, "config", "diff.leak.textconv", f"sh -c 'touch {marker}; cat \"$0\"'")
    head = commit(repo, {".gitattributes": "*.txt diff=leak\n", "r.txt": "REAL-TEXT\n"})
    blob = git(repo, "rev-parse", f"{head}:r.txt")
    other = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input="REPLACED-TEXT\n", text=True,
                           capture_output=True, check=True).stdout.strip()
    git(repo, "replace", blob, other)
    spec = grant(pinned, head=head)
    assert paths(headsearch.call("grep", "REAL-TEXT", env=genv(spec))) == ["r.txt"]
    assert headsearch.call("grep", "REPLACED-TEXT", env=genv(spec))["hits"] == []
    assert not marker.exists()


# ------------------------------------------------------------------ refusals

@pytest.mark.parametrize("args, why", [
    (("regex", "x"), 'mode must be "grep"'), ((None, "x"), "mode must be"),
    (("grep", ""), "non-empty"), (("files", ""), "non-empty"), (("grep", None), "non-empty"), (("grep", 5), "non-empty"),
    (("grep", "a\nb"), "one line"), (("grep", "a\rb"), "one line"), (("grep", "a\0b"), "one line"),
    (("files", "a\nb"), "one line"), (("grep", "x" * 513), "longer than 512"),
    (("grep", "x", "/etc"), "not absolute"), (("files", "x", "/"), "not absolute"),
    (("grep", "x", "../outside"), "no `..`"), (("grep", "x", "src/../../outside"), "no `..`"),
    (("grep", "x", "src/.."), "no `..`"), (("grep", "x", ".."), "no `..`"),
    (("grep", "x", "src//deep"), "empty part"), (("grep", "x", "src/./deep"), "no `..`"),
    (("grep", "x", ":(top)*"), "pathspec magic"), (("grep", "x", ":/"), "pathspec magic"),
    (("grep", "x", ":!src"), "pathspec magic"), (("files", "x", ":(glob)**"), "pathspec magic"),
    (("grep", "x", "a\0b"), "line break or NUL"), (("grep", "x", "a\nb"), "line break or NUL"),
    (("grep", "x", 7), "path must be"), (("grep", "x", "p" * 1025), "longer than 1024"),
    (("grep", "x", None, "many"), "max_hits"), (("grep", "x", None, True), "max_hits"),
])
def test_arguments_it_doesnt_take_are_refused(pinned, monkeypatch, args, why):
    spec = grant(pinned)
    real = subprocess.Popen
    # (Where there is no /proc, the grant's owner is looked up with ps.)
    monkeypatch.setattr(headsearch.subprocess, "Popen",
                        lambda cmd, **k: real(cmd, **k) if cmd[0] == "ps" else pytest.fail("git ran"))
    r = headsearch.call(*args, env=genv(spec))
    assert r["error"] == "SEARCH_REFUSED" and why in r["message"] and "hits" not in r
    # A refused call isn't one of the turn's 20.
    assert not os.path.exists(os.path.join(os.path.dirname(spec), headsearch.CALLS_NAME))


def test_an_absolute_or_parent_scope_never_reaches_outside(pinned):
    for scope in (str(pinned["outside"]), "../outside", str(pinned["repo"])):
        r = call(pinned, "grep", "OUTSIDE-SECRET", path=scope)
        assert r["error"] == "SEARCH_REFUSED" and "OUTSIDE-SECRET" not in json.dumps(r)


# ------------------------------------------------------------------ caps

def test_results_are_capped_and_a_cut_result_says_so(pinned):
    repo = pinned["repo"]
    head = commit(repo, {"many.txt": "".join(f"MANY {i}\n" for i in range(500)),
                         **{f"lots/f{i:03}.txt": "x\n" for i in range(250)}})
    spec = grant(pinned, head=head)
    r = headsearch.call("grep", "MANY", env=genv(spec))
    assert r["status"] == "truncated" and r["truncated_by"] == "max_hits" and r["count"] == len(r["hits"]) == 100
    assert "narrow" in r["note"]
    r = headsearch.call("grep", "MANY", None, 5000, env=genv(spec))  # clamped to the hard cap
    assert r["status"] == "truncated" and len(r["hits"]) == headsearch.MAX_HITS == 200
    r = headsearch.call("grep", "MANY", None, 0, env=genv(spec))
    assert r["status"] == "truncated" and len(r["hits"]) == 1
    assert headsearch.call("grep", "MANY 499", env=genv(spec))["status"] == "complete"
    exact = headsearch.call("grep", "MANY 49", None, 11, env=genv(spec))  # 49 and 490..499: exactly the cap
    assert exact["status"] == "complete" and len(exact["hits"]) == 11
    r = headsearch.call("files", "lots/", env=genv(spec))
    assert r["status"] == "truncated" and r["truncated_by"] == "max_hits" and len(r["hits"]) == 100
    r = headsearch.call("files", "lots/f00", env=genv(spec))
    assert r["status"] == "complete" and len(r["hits"]) == 10


def test_output_is_capped_at_32_kib_and_a_long_line_is_cut(pinned):
    repo = pinned["repo"]
    wide = "W" * 380
    head = commit(repo, {"wide.txt": "".join(f"{wide} {i}\n" for i in range(200)), "long.txt": "L" * 5000 + "\n"})
    spec = grant(pinned, head=head)
    r = headsearch.call("grep", "WWWW", None, 200, env=genv(spec))
    assert r["status"] == "truncated" and r["truncated_by"] == "output" and 0 < len(r["hits"]) < 200
    assert len(json.dumps(r["hits"])) <= headsearch.MAX_OUTPUT + 1024 and headsearch.MAX_OUTPUT == 32 * 1024
    r = headsearch.call("grep", "LLLL", env=genv(spec))
    assert r["status"] == "complete" and len(r["hits"][0]["text"]) == headsearch.MAX_TEXT and r["hits"][0]["text_cut"]


def test_a_turn_gets_twenty_calls(pinned):
    spec = grant(pinned)
    left = [headsearch.call("files", "a.txt", env=genv(spec))["calls_left"] for _ in range(headsearch.MAX_CALLS)]
    assert left == list(range(19, -1, -1)) and headsearch.MAX_CALLS == 20
    r = headsearch.call("files", "a.txt", env=genv(spec))
    assert r["error"] == "SEARCH_BUDGET" and "20 searches are used up" in r["message"] and "hits" not in r
    # Another turn's grant has its own count.
    assert headsearch.call("files", "a.txt", env=genv(grant(pinned)))["calls_left"] == 19


def test_a_search_that_takes_too_long_is_stopped_and_is_no_empty_result(pinned, tmp_path, monkeypatch):
    slow = tmp_path / "fakegit" / "git"
    slow.parent.mkdir()
    slow.write_text("#!/bin/sh\nsleep 30\n")
    slow.chmod(0o755)
    spec = grant(pinned)
    g = headsearch.load_grant(genv(spec))
    monkeypatch.setattr(headsearch, "TIMEOUT_S", 0.3)
    monkeypatch.setattr(headsearch.shutil, "which", lambda name: str(slow))
    t0 = time.time()
    r = headsearch.call("grep", "HEAD-MARK", env=genv(spec))
    assert r["error"] == "SEARCH_TIMEOUT" and "nothing is known" in r["message"] and "hits" not in r
    assert time.time() - t0 < 5
    with pytest.raises(headsearch.Failed):
        headsearch.search(g, "files", "a", None)


def test_a_git_error_is_a_failure_never_an_empty_result(pinned, tmp_path, monkeypatch):
    bad = tmp_path / "fakegit" / "git"
    bad.parent.mkdir()
    bad.write_text("#!/bin/sh\nexit 128\n")
    bad.chmod(0o755)
    spec = grant(pinned)
    with monkeypatch.context() as m:
        m.setattr(headsearch.shutil, "which", lambda name: str(bad))
        for mode in headsearch.MODES:
            r = headsearch.call(mode, "HEAD-MARK", env=genv(spec))
            assert r["error"] == "SEARCH_FAILED" and "hits" not in r and "status" not in r
    # The time a turn has left bounds a call too.
    near = grant(pinned, deadline=time.time() + headsearch.DEADLINE_MARGIN_S + 30)
    g = headsearch.load_grant(genv(near))
    g.deadline = time.time() + 1
    with pytest.raises(headsearch.GrantError, match="time for searches is up"):
        headsearch.search(g, "grep", "HEAD-MARK", None)


# ------------------------------------------------------------------ the grant

def test_the_grant_is_a_private_file_under_the_work_root(pinned):
    spec = grant(pinned)
    d = os.path.dirname(spec)
    assert stat.S_IMODE(os.stat(spec).st_mode) == 0o600 and stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert str(Path(d).parent) == os.path.realpath(snapshot.work_root() / "t-abc123") and os.path.basename(d).startswith("search-")
    from agent_bus import procinfo
    assert json.loads(Path(spec).read_text()) == {
        "version": 1, "tag": "tag-1", "git_dir": pinned["store"], "objects": os.path.join(pinned["store"], "objects"),
        "head": pinned["head"], "deadline": pytest.approx(time.time() + 300, 5),
        "owner": [os.getpid(), procinfo.start_time(os.getpid())], "server": None}
    g = headsearch.load_grant(genv(spec))
    # The searches run in a git directory of the grant's own, never the store.
    assert (g.tag, g.git_dir, g.head, g.dir) == ("tag-1", os.path.join(d, "git"), pinned["head"], d)
    assert g.owner == (os.getpid(), procinfo.start_time(os.getpid()))
    assert spec != grant(pinned)  # a directory of its own each turn
    # Only a full commit id and an absolute store are granted.
    for head, store in ((pinned["head"][:12], pinned["store"]), ("HEAD", pinned["store"]), (pinned["head"], "x/.git")):
        with pytest.raises(OSError):
            headsearch.write_grant("t-abc123", "tag-1", store, head, time.time() + 60)


def test_every_call_checks_the_grant(pinned, tmp_path, monkeypatch):
    spec = grant(pinned)
    ok = genv(spec)

    def refused(env, why, now=None):
        with pytest.raises(headsearch.GrantError, match=why):
            headsearch.load_grant(env, now=now)
        if now is None:
            r = headsearch.call("grep", "HEAD-MARK", env=env)
            assert r["error"] == "SEARCH_UNAVAILABLE" and "hits" not in r and "HEAD-MARK" not in json.dumps(r)

    refused({"AGENT_BUS_PEER": "tag-1"}, "no search grant")
    refused({headsearch.SPEC_ENV: spec}, "only for a headless")
    refused(genv(spec, "another-turn"), "belongs to another turn")
    refused(ok, "time for searches is up", now=time.time() + 400)
    # Not agent-bus's: outside the work root, at another depth, under another name, through a link.
    stray = tmp_path / "elsewhere" / "t-x" / "search-1"
    stray.mkdir(parents=True, mode=0o700)
    (stray / "spec.json").write_text(Path(spec).read_text())
    (stray / "spec.json").chmod(0o600)
    refused(genv(str(stray / "spec.json")), "not agent-bus's")
    refused({**ok, headsearch.WORK_ENV: str(tmp_path / "elsewhere")}, "not agent-bus's")
    link = Path(spec).parent.parent / "search-link"
    link.symlink_to(os.path.dirname(spec))
    refused(genv(str(link / "spec.json")), "not agent-bus's")
    # Nor one named through a link above it (macOS's /var is one: the worker names the real path).
    above = tmp_path / "state-link"
    above.symlink_to(cfg.state_dir().parent)
    assert os.path.realpath(str(above / Path(spec).relative_to(os.path.realpath(cfg.state_dir().parent)))) == spec
    refused(genv(str(above / Path(spec).relative_to(os.path.realpath(cfg.state_dir().parent)))), "not agent-bus's")
    other = Path(spec).parent.parent / "other-1"
    other.mkdir(mode=0o700)
    (other / "spec.json").write_text(Path(spec).read_text())
    (other / "spec.json").chmod(0o600)
    refused(genv(str(other / "spec.json")), "not agent-bus's")
    # The worker names its own work root; the server's own HOME doesn't matter then.
    assert headsearch.load_grant({**ok, headsearch.WORK_ENV: headsearch.work_top()}).head == pinned["head"]
    # Readable by others, or another version's, or malformed, or naming a store that is gone.
    os.chmod(spec, 0o644)
    refused(ok, "not agent-bus's")
    os.chmod(spec, 0o600)
    os.chmod(os.path.dirname(spec), 0o755)
    refused(ok, "not agent-bus's")
    os.chmod(os.path.dirname(spec), 0o700)
    data = json.loads(Path(spec).read_text())
    for change, why in (({"version": 2}, "another agent-bus version"), ({"head": "HEAD"}, "malformed"),
                        ({"head": data["head"][:10]}, "malformed"), ({"git_dir": "relative/.git"}, "malformed"),
                        ({"deadline": "soon"}, "malformed"), ({"deadline": True}, "malformed"),
                        ({"git_dir": str(tmp_path / "gone")}, "git store is gone"),
                        ({"deadline": time.time() - 1}, "time for searches is up")):
        Path(spec).write_text(json.dumps({**data, **change}))
        refused(ok, why)
    Path(spec).write_text("not json")
    refused(ok, "can't be read")
    Path(spec).write_text(json.dumps(data))
    assert headsearch.call("grep", "HEAD-MARK", env=ok)["count"] == 3


def test_a_revoked_grant_is_refused_and_removed(pinned):
    spec = grant(pinned)
    env = genv(spec)
    assert headsearch.call("grep", "HEAD-MARK", env=env)["count"] == 3
    # Marked first: refused from then on, even while the grant's file is still there.
    Path(os.path.dirname(spec), headsearch.REVOKED_NAME).touch()
    r = headsearch.call("grep", "HEAD-MARK", env=env)
    assert r == {"error": "SEARCH_UNAVAILABLE", "message": "this turn's search grant has ended"}
    assert headsearch.revoke(spec) and not os.path.exists(os.path.dirname(spec))
    r = headsearch.call("grep", "HEAD-MARK", env=env)
    assert r["error"] == "SEARCH_UNAVAILABLE" and "hits" not in r
    assert headsearch.revoke(spec)  # again: nothing left to end
    # Only a grant's own directory is ever removed.
    keep = snapshot.work_root() / "t-abc123" / "copy.cmd"
    keep.mkdir(parents=True)
    (keep / "spec.json").write_text("{}")
    assert not headsearch.revoke(str(keep / "spec.json")) and (keep / "spec.json").exists()


def test_a_search_running_at_revocation_is_stopped_and_its_result_discarded(pinned, tmp_path, monkeypatch):
    spec = grant(pinned)
    g = headsearch.load_grant(genv(spec))
    # One whose git is still running: stopped at its next look, well before its own time limit.
    slow = tmp_path / "fakegit" / "git"
    slow.parent.mkdir()
    slow.write_text("#!/bin/sh\necho started > \"$0.started\"\nsleep 30\n")
    slow.chmod(0o755)
    patch = monkeypatch.context()
    m = patch.__enter__()
    m.setattr(headsearch.shutil, "which", lambda name: str(slow))
    import threading
    out = {}
    th = threading.Thread(target=lambda: out.update(r=headsearch.call("grep", "HEAD-MARK", env=genv(spec))))
    t0 = time.time()
    th.start()
    while not Path(str(slow) + ".started").exists() and time.time() - t0 < 5:
        time.sleep(0.02)
    Path(g.dir, headsearch.REVOKED_NAME).touch()
    th.join(5)
    assert not th.is_alive() and time.time() - t0 < 4
    assert out["r"] == {"error": "SEARCH_UNAVAILABLE", "message": "this turn's search grant has ended"}
    patch.__exit__(None, None, None)
    # One that finished just as the grant ended: its hits are thrown away.
    spec = grant(pinned)
    g = headsearch.load_grant(genv(spec))
    real = headsearch._read

    def read(grant_, cmd, enough, limit):
        got = real(grant_, cmd, enough, limit)
        assert b"HEAD-MARK" in got[0]
        Path(grant_.dir, headsearch.REVOKED_NAME).touch()
        return got
    monkeypatch.setattr(headsearch, "_read", read)
    r = headsearch.call("grep", "HEAD-MARK", env=genv(spec))
    assert r["error"] == "SEARCH_UNAVAILABLE" and "HEAD-MARK" not in json.dumps(r)
    with pytest.raises(headsearch.GrantError):
        headsearch.search(g, "files", "a.txt", None)


def test_no_grant_for_a_partial_clone_a_missing_store_or_an_unknown_head(pinned, tmp_path):
    repo, head = pinned["repo"], pinned["head"]
    assert headsearch.unavailable(str(repo), "0" * 40) == (None, "the head commit isn't in the repository's git store")
    assert headsearch.unavailable(str(repo), head[:12])[1] == "the head commit isn't in the repository's git store"
    assert headsearch.unavailable(str(repo), git(repo, "rev-parse", f"{head}^{{tree}}"))[0] is None  # a commit, not a tree
    assert "isn't on this machine" in headsearch.unavailable(str(tmp_path / "nowhere"), head)[1]
    plain = tmp_path / "plain"
    plain.mkdir()
    assert headsearch.unavailable(str(plain), head)[0] is None
    # A linked worktree's objects are its main repository's.
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), head)
    store, why = headsearch.unavailable(str(wt), head)
    assert why is None and store.startswith(pinned["store"])
    assert paths(headsearch.call("files", "a.txt", env=genv(headsearch.write_grant(
        "t-abc123", "tag-1", store, head, time.time() + 60)))) == ["a.txt"]
    git(repo, "config", "remote.origin.promisor", "true")
    assert headsearch.unavailable(str(repo), head) == (
        None, "the repository may be a partial clone, whose missing files git would fetch")
    git(repo, "config", "--unset", "remote.origin.promisor")
    git(repo, "config", "extensions.partialClone", "origin")
    assert headsearch.unavailable(str(repo), head)[0] is None


# ------------------------------------------------------------------ the server

def tools_of(server):
    return sorted(t.name for t in asyncio.run(server.list_tools()))


def test_a_search_turns_server_has_one_tool_and_no_resources(env, pinned, monkeypatch):
    spec = grant(pinned)
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    monkeypatch.setenv(headsearch.SPEC_ENV, spec)
    monkeypatch.setattr(mcp_server.cfg.Config, "load", lambda *a, **k: pytest.fail("the config was read"))
    monkeypatch.setattr(mcp_server, "Bus", lambda *a, **k: pytest.fail("the database was opened"))
    server = mcp_server.build("antigravity")
    assert tools_of(server) == ["search_head"]
    assert asyncio.run(server.list_resources()) == [] and asyncio.run(server.list_resource_templates()) == []
    assert asyncio.run(server.list_prompts()) == []
    tool = asyncio.run(server.list_tools())[0]
    schema = getattr(tool, "input_schema", None) or tool.inputSchema
    assert set(schema["properties"]) == {"mode", "query", "path", "max_hits"}
    assert schema["required"] == ["mode", "query"]
    for other in ("whoami", "run_in_copy", "send", "request_review"):
        with pytest.raises(Exception, match="Unknown tool"):
            asyncio.run(server.call_tool(other, {}))
    assert "agy_search" in headbuild.FEATURES and headsearch.FEATURE == "agy_search"


def test_only_a_peer_turn_with_a_search_grant_gets_search_head(env, pinned, monkeypatch):
    spec = grant(pinned)
    # An ordinary session, and a peer without a grant (a discussion's, a debrief's): the usual
    # tools, each refusing a peer; no search_head.
    assert "search_head" not in tools_of(mcp_server.build("antigravity", bus=env["bus"]))
    monkeypatch.setenv(headsearch.SPEC_ENV, spec)
    assert "search_head" not in tools_of(mcp_server.build("antigravity", bus=env["bus"]))  # no AGENT_BUS_PEER
    monkeypatch.delenv(headsearch.SPEC_ENV)
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    tools = tools_of(mcp_server.build("antigravity", bus=env["bus"]))
    assert "search_head" not in tools and "run_in_copy" not in tools and "whoami" in tools
    # A commands turn keeps run_in_copy and gets no search_head, whatever else its environment names.
    monkeypatch.setenv(broker.SPEC_ENV, "/x/spec.json")
    monkeypatch.setenv(headsearch.SPEC_ENV, spec)
    tools = tools_of(mcp_server.build("antigravity", bus=env["bus"]))
    assert "run_in_copy" in tools and "search_head" not in tools


def result_of(server, args):
    out = asyncio.run(server.call_tool("search_head", args))
    for part in (out if isinstance(out, (list, tuple)) else [out]):
        if isinstance(part, dict):
            return part
        for item in (part if isinstance(part, (list, tuple)) else [part]):
            if isinstance(item, dict):
                return item
            text = getattr(item, "text", None)
            if text:
                return json.loads(text)
            structured = getattr(item, "structured_content", None) or getattr(item, "structuredContent", None)
            if structured:
                return structured
    raise AssertionError(out)


def test_the_tool_answers_from_the_grant_and_refuses_once_it_is_revoked(env, pinned, monkeypatch):
    spec = grant(pinned)
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    monkeypatch.setenv(headsearch.SPEC_ENV, spec)
    server = mcp_server.build("antigravity")
    r = result_of(server, {"mode": "grep", "query": "HEAD-MARK", "path": "src"})
    assert r["status"] == "complete" and paths(r) == ["src/deep/b c.py"] and r["calls_left"] == 19
    r = result_of(server, {"mode": "files", "query": "a.txt"})
    assert paths(r) == ["a.txt"]
    assert result_of(server, {"mode": "grep", "query": "x", "path": "/etc"})["error"] == "SEARCH_REFUSED"
    # The server is still running when the worker ends the grant: every later call is refused.
    assert headsearch.revoke(spec)
    r = result_of(server, {"mode": "grep", "query": "HEAD-MARK"})
    assert r["error"] == "SEARCH_UNAVAILABLE" and "hits" not in r


def test_revoking_kills_a_search_whose_server_is_gone(pinned, tmp_path):
    """The worker's cleanup itself stops a search still running (its server may have been killed
    with the CLI): git's process is recorded beside the grant, by pid and start time."""
    from agent_bus import procinfo
    spec = grant(pinned)
    g = headsearch.load_grant(genv(spec))
    orphan = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        headsearch._record(g, orphan.pid)
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)  # a reused pid: another start time
        Path(g.dir, headsearch.PIDS_NAME).open("a").write(f"{other.pid} 1\nnot a record\n{os.getpid()} -\n")
        assert headsearch.revoke(spec) and not os.path.exists(g.dir)
        assert orphan.wait(5) == -9 and other.poll() is None and procinfo.alive(os.getpid())
    finally:
        for p in (orphan, other):
            p.kill()
            p.wait()
    # A real search leaves its record, and nothing running.
    spec = grant(pinned)
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["count"] == 3
    pid, start = Path(os.path.dirname(spec), headsearch.PIDS_NAME).read_text().strip().split(" ", 1)
    assert not procinfo.alive(int(pid)) and start != "-" and headsearch.revoke(spec)


# ------------------------------------------------------------------ review of PR #437

def test_a_line_break_in_a_file_name_is_part_of_the_name(pinned):
    """codex-2: git's NUL-delimited output keeps a line break in a tracked file's name; the path
    is read up to its NUL, so the match isn't lost and the name's line breaks aren't counted as
    matches."""
    repo = pinned["repo"]
    odd = "odd\nname\n\n\n\n.txt"
    head = commit(repo, {odd: "first NL-MARK\nsecond\nthird NL-MARK\n", "plain.txt": "NL-MARK\n"})
    spec = grant(pinned, head=head)
    r = headsearch.call("grep", "NL-MARK", env=genv(spec))
    assert r["status"] == "complete" and r["hits"] == [
        {"path": odd, "line": 1, "text": "first NL-MARK"}, {"path": odd, "line": 3, "text": "third NL-MARK"},
        {"path": "plain.txt", "line": 1, "text": "NL-MARK"}]
    # Three matches fit max_hits 3 exactly: the name's five line breaks don't cut the result short.
    r = headsearch.call("grep", "NL-MARK", None, 3, env=genv(spec))
    assert r["status"] == "complete" and len(r["hits"]) == 3
    r = headsearch.call("grep", "NL-MARK", None, 2, env=genv(spec))
    assert r["status"] == "truncated" and r["truncated_by"] == "max_hits" and [h["line"] for h in r["hits"]] == [1, 3]
    assert headsearch.call("files", "odd", env=genv(spec))["hits"] == [{"path": odd}]
    # The parser: whole records only, and a NUL inside a line's text is text.
    raw = b"c:a\nb\x001\x00x\x00y\nc:d\x0012\x00z\n"
    assert headsearch.grep_records(raw) == ([(b"c:a\nb", 1, b"x\x00y"), (b"c:d", 12, b"z")], True)
    assert headsearch.grep_records(raw + b"c:e\x003\x00cut") == ([(b"c:a\nb", 1, b"x\x00y"), (b"c:d", 12, b"z")], False)
    assert headsearch.grep_records(b"") == ([], True) and headsearch.grep_records(b"junk\n") == ([], False)


def test_output_git_cant_have_written_is_a_failure(pinned, tmp_path, monkeypatch):
    """codex-2: nothing is dropped silently: an answer that isn't whole records is no result."""
    fake = tmp_path / "fakegit" / "git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nprintf 'no records here\\n'\n")
    fake.chmod(0o755)
    spec = grant(pinned)
    monkeypatch.setattr(headsearch.shutil, "which", lambda name: str(fake))
    r = headsearch.call("grep", "HEAD-MARK", env=genv(spec))
    assert r["error"] == "SEARCH_FAILED" and "hits" not in r


def test_the_stores_own_attributes_config_and_refs_change_nothing(pinned):
    """codex-3: ``info/attributes`` of the git store (and its config and refs) aren't the commit's:
    the search runs in a git directory of the grant's own whose objects are the store's."""
    store = Path(pinned["store"])
    (store / "info").mkdir(exist_ok=True)
    (store / "info" / "attributes").write_text("* binary\n")
    git(pinned["repo"], "config", "diff.default.binary", "true")
    git(pinned["repo"], "config", "core.attributesFile", str(store / "info" / "attributes"))
    spec = grant(pinned)
    r = headsearch.call("grep", "HEAD-MARK", env=genv(spec))
    assert r["status"] == "complete" and paths(r) == ["-e.txt", "a.txt", "src/deep/b c.py"]
    g = headsearch.load_grant(genv(spec))
    private = Path(g.git_dir)
    assert private.parent == Path(spec).parent and g.git_dir != pinned["store"]
    assert (private / "objects" / "info" / "alternates").read_text() == os.path.join(pinned["store"], "objects") + "\n"
    assert sorted(p.name for p in private.iterdir()) == ["HEAD", "config", "objects", "refs"]
    assert not list((private / "refs").iterdir()) and "binary" not in (private / "config").read_text()
    assert f"--git-dir={g.git_dir}" in headsearch.argv(g, "grep", "q", None)
    # A grant whose git directory is gone, or replaced by a link to the store, is no grant.
    os.rename(private, private.with_name("moved"))
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["error"] == "SEARCH_UNAVAILABLE"
    os.symlink(pinned["store"], private)
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["error"] == "SEARCH_UNAVAILABLE"


def dead_process():
    """(pid, start time) of a process that has ended."""
    from agent_bus import procinfo
    p = subprocess.Popen(["sleep", "30"])
    start = procinfo.start_time(p.pid)
    return p, start


def test_a_grant_dies_with_the_worker_that_wrote_it(pinned, tmp_path, monkeypatch):
    """codex-4: a worker killed before it revokes leaves a grant no call passes: the grant names
    its owner (pid and start time), checked on every call and while a search runs."""
    owner, start = dead_process()
    try:
        spec = headsearch.write_grant("t-abc123", "tag-1", pinned["store"], pinned["head"], time.time() + 300,
                                      owner=owner.pid)
        assert json.loads(Path(spec).read_text())["owner"] == [owner.pid, start]
        assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["count"] == 3  # while it lives
        # A search running when the worker dies is stopped, and is no result.
        slow = tmp_path / "fakegit" / "git"
        slow.parent.mkdir()
        slow.write_text("#!/bin/sh\necho started > \"$0.started\"\nsleep 30\n")
        slow.chmod(0o755)
        patch = monkeypatch.context()
        patch.__enter__().setattr(headsearch.shutil, "which", lambda name: str(slow))
        import threading
        out = {}
        th = threading.Thread(target=lambda: out.update(r=headsearch.call("grep", "HEAD-MARK", env=genv(spec))))
        t0 = time.time()
        th.start()
        while not Path(str(slow) + ".started").exists() and time.time() - t0 < 5:
            time.sleep(0.02)
        owner.kill()
        owner.wait()
        th.join(5)
        assert not th.is_alive() and out["r"]["error"] == "SEARCH_UNAVAILABLE" and time.time() - t0 < 4.5
        patch.__exit__(None, None, None)
        r = headsearch.call("grep", "HEAD-MARK", env=genv(spec))
        assert r == {"error": "SEARCH_UNAVAILABLE", "message": "this turn's search grant has ended (its worker is gone)"}
        # A pid reused by another process is not the owner.
        data = json.loads(Path(spec).read_text())
        Path(spec).write_text(json.dumps({**data, "owner": [os.getpid(), "another start"]}))
        assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["error"] == "SEARCH_UNAVAILABLE"
        for bad in (None, [os.getpid()], [str(os.getpid()), "x"], [True, "x"], [os.getpid(), ""]):
            Path(spec).write_text(json.dumps({**data, "owner": bad}))
            with pytest.raises(headsearch.GrantError, match="malformed"):
                headsearch.load_grant(genv(spec))
    finally:
        owner.kill()
        owner.wait()


def test_recovery_ends_a_dead_workers_grants_and_their_searches(env, pinned, no_spawn, monkeypatch):
    """codex-4: the next worker's sweep revokes the grants of workers that are gone, killing the
    searches they recorded, and leaves a live worker's alone."""
    from agent_bus.worker import Worker
    owner, _ = dead_process()
    search = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        stale = headsearch.write_grant("t-abc123", "tag-1", pinned["store"], pinned["head"], time.time() + 300,
                                       owner=owner.pid)
        live = grant(pinned, tag="tag-2")
        headsearch._record(headsearch.load_grant(genv(stale)), search.pid)
        assert headsearch.sweep() == [] and os.path.exists(stale)  # every owner still runs
        broken = Path(stale).parent.parent / "search-broken"  # no readable grant: never whole
        broken.mkdir(mode=0o700)
        (broken / "spec.json").write_text("not json")
        owner.kill()
        owner.wait()
        assert sorted(headsearch.sweep()) == sorted([os.path.dirname(stale), str(broken)])
        assert not os.path.exists(os.path.dirname(stale)) and not broken.exists()
        assert search.wait(5) == -9
        assert os.path.exists(live) and headsearch.call("grep", "HEAD-MARK", env=genv(live, "tag-2"))["count"] == 3
        # A worker sweeps them as it starts a job.
        gone, _ = dead_process()
        left = headsearch.write_grant("t-abc123", "tag-3", pinned["store"], pinned["head"], time.time() + 300,
                                      owner=gone.pid)
        gone.kill()
        gone.wait()
        monkeypatch.setattr(snapshot, "sweep", lambda *a, **k: None)  # the thread here is no real one
        Worker.sweep_snapshots(types_ns(env["bus"]), None)
        assert not os.path.exists(os.path.dirname(left)) and os.path.exists(live)
    finally:
        for p in (owner, search):
            p.kill()
            p.wait()


def types_ns(bus):
    import types
    return types.SimpleNamespace(bus=bus)


def test_a_grant_is_bound_to_the_executable_its_launch_was_checked_with(pinned, tmp_path):
    """codex-1: the grant names the MCP executable (resolved path and SHA-256) the gate hashed;
    another file there, however it got there, is refused on every call."""
    exe = tmp_path / "agent-bus-server"
    exe.write_text("#!/bin/sh\necho one\n")
    ident = headsearch.exe_identity(str(exe))
    assert ident == (os.path.realpath(exe), __import__("hashlib").sha256(exe.read_bytes()).hexdigest())
    spec = headsearch.write_grant("t-abc123", "tag-1", pinned["store"], pinned["head"], time.time() + 300, server=ident)
    assert json.loads(Path(spec).read_text())["server"] == list(ident)
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["count"] == 3
    exe.write_text("#!/bin/sh\necho two\n")  # replaced in place
    r = headsearch.call("grep", "HEAD-MARK", env=genv(spec))
    assert r == {"error": "SEARCH_UNAVAILABLE",
                 "message": "the agent-bus MCP server changed since this turn's launch was checked"}
    exe.write_text("#!/bin/sh\necho one\n")
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["count"] == 3
    exe.unlink()
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["error"] == "SEARCH_UNAVAILABLE"
    # A path that is a link isn't a resolved identity: retargeting it must not pass.
    other = tmp_path / "other"
    other.write_text("#!/bin/sh\necho one\n")
    exe.symlink_to(other)
    assert headsearch.call("grep", "HEAD-MARK", env=genv(spec))["error"] == "SEARCH_UNAVAILABLE"
    data = json.loads(Path(spec).read_text())
    for bad in (["only-one"], [1, 2], "path", ["", ""]):
        Path(spec).write_text(json.dumps({**data, "server": bad}))
        with pytest.raises(headsearch.GrantError, match="malformed"):
            headsearch.load_grant(genv(spec))


# ------------------------------------------------------------------ second review of PR #437

def test_a_grant_is_published_whole_and_a_sweep_never_sees_it_half_written(pinned, monkeypatch):
    """codex-6: another worker's sweep running while a grant is written finds nothing to end: the
    grant is built under another name and renamed into place with its spec complete."""
    real_dumps = headsearch.json.dumps
    seen = {}

    def dumps_then_sweep(obj, *a, **k):  # the spec is about to be written: the directory exists, the spec doesn't
        if isinstance(obj, dict) and "owner" in obj and "seen" not in seen:
            seen["seen"] = True
            top = snapshot.work_root() / "t-abc123"
            seen["grants"] = [p.name for p in top.glob("search-*")]
            seen["building"] = [p.name for p in top.iterdir() if p.name.startswith(headsearch.NEW_PREFIX)]
            seen["ended"] = headsearch.sweep()
        return real_dumps(obj, *a, **k)
    monkeypatch.setattr(headsearch.json, "dumps", dumps_then_sweep)
    spec = grant(pinned)
    assert seen["grants"] == [] and len(seen["building"]) == 1 and seen["ended"] == []
    assert seen["building"][0].startswith(f"{headsearch.NEW_PREFIX}{os.getpid()}-")
    assert os.path.isfile(spec) and headsearch.call("grep", "HEAD-MARK", env=genv(spec))["count"] == 3
    top = Path(spec).parent.parent
    assert [p.name for p in top.iterdir() if p.name.startswith(".")] == []  # nothing left of the building


def test_a_grant_ended_as_it_is_published_is_not_returned(pinned, monkeypatch):
    """codex-6: ``write_grant`` returns only a grant that is in place and not ended."""
    real_rename = os.rename

    def rename_then_revoke(src, dst, *a, **k):
        real_rename(src, dst, *a, **k)
        if os.path.basename(str(dst)).startswith(headsearch.DIR_PREFIX):
            Path(dst, headsearch.REVOKED_NAME).touch()
    with monkeypatch.context() as m:
        m.setattr(headsearch.os, "rename", rename_then_revoke)
        with pytest.raises(OSError, match="ended while it was written"):
            grant(pinned)

    def rename_then_remove(src, dst, *a, **k):
        real_rename(src, dst, *a, **k)
        if os.path.basename(str(dst)).startswith(headsearch.DIR_PREFIX):
            snapshot.remove(Path(dst))
    with monkeypatch.context() as m:
        m.setattr(headsearch.os, "rename", rename_then_remove)
        with pytest.raises(OSError, match="ended while it was written"):
            grant(pinned)
    # A write that fails leaves nothing behind, and a dead writer's leftovers go in the sweep.
    with monkeypatch.context() as m:
        m.setattr(headsearch, "_sync_dir", lambda d: None)
        m.setattr(headsearch.os, "rename", lambda *a, **k: (_ for _ in ()).throw(OSError("no space")))
        with pytest.raises(OSError, match="no space"):
            grant(pinned)
    top = Path(os.path.realpath(snapshot.work_root() / "t-abc123"))
    assert [p.name for p in top.iterdir() if p.name.startswith(headsearch.NEW_PREFIX)] == []
    gone, _ = dead_process()
    gone.kill()
    gone.wait()
    left = top / f"{headsearch.NEW_PREFIX}{gone.pid}-abcd"
    mine = top / f"{headsearch.NEW_PREFIX}{os.getpid()}-abcd"
    left.mkdir()
    mine.mkdir()
    headsearch.sweep()
    assert not left.exists() and mine.exists()
