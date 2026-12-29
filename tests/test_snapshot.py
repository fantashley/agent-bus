"""#111: every reviewer reads files exactly as of the pinned head, from a read-only snapshot."""
import json
import os
import stat
import subprocess
import time

import pytest

from agent_bus import config as cfg
from agent_bus import prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.peers import adapter
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_review_rounds import git_repo
from conftest import agy_reads


def sh(repo, *argv):
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True, env=genv).stdout.strip()


def ensure(*a, **kw):
    """snapshot.ensure, with the head's hold (#166) let go at once, as a job that ended:
    these tests build heads one after another, as the workers of consecutive jobs do."""
    snap = snapshot.ensure(*a, **kw)
    snapshot.release(snap.hold)
    snap.hold = None
    return snap


def calls(env):
    return [json.loads(line) for line in env["log"].read_text().splitlines()] if env["log"].exists() else []


def layout(repo):
    """A repo whose head differs from its working copy, with an ignored directory, a
    subdirectory, an executable, and symlinks in and out of the tree."""
    base, commit = git_repo(repo)
    (repo / ".gitignore").write_text("node_modules/\n")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('head')\n")
    (repo / "src" / "other.py").write_text("x = 1\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("guide\n")
    (repo / "run.sh").write_text("#!/bin/sh\n")
    (repo / "run.sh").chmod(0o755)
    os.symlink("src/app.py", repo / "link-in")
    os.symlink("/etc/hostname", repo / "link-out")
    os.symlink("../../outside", repo / "src" / "link-up")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "layout")
    head = sh(repo, "git", "rev-parse", "HEAD")
    # The working copy moves on, and has ignored and untracked files.
    (repo / "src" / "app.py").write_text("print('working copy')\n")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "dep.js").write_text("x\n")
    (repo / "untracked.txt").write_text("u\n")
    return base, head


def test_snapshot_is_exactly_the_head_and_read_only(env):
    repo = env["repo"]
    base, head = layout(repo)
    snap = ensure(str(repo), "t-abc", base, head, 10**9)
    root = snapshot.root() / "t-abc" / head
    assert snap.mode == "full" and snap.path == str(root)
    assert (root / "src" / "app.py").read_text() == "print('head')\n"
    assert not (root / "node_modules").exists() and not (root / "untracked.txt").exists()
    assert os.readlink(root / "link-in") == "src/app.py"  # in the tree: kept
    assert not os.path.lexists(root / "link-out") and not os.path.lexists(root / "src" / "link-up")
    assert snap.skipped == 2
    assert os.access(root / "run.sh", os.X_OK) and not os.access(root / "src" / "app.py", os.X_OK)
    for p in (root, root / "src", root / "src" / "app.py"):
        assert not stat.S_IMODE(os.stat(p).st_mode) & 0o222, p
    with pytest.raises(PermissionError):
        (root / "src" / "new.txt").write_text("no")
    assert "src/app.py" in snap.files and "link-in" in snap.files and "link-out" not in snap.files
    assert snap.changed == [".gitignore", "docs/guide.md", "link-in", "link-out", "run.sh", "src/app.py",
                            "src/link-up", "src/other.py"]
    assert snap.tree_files == len(snap.files) + 2
    # Outside the repository, under agent-bus's own state.
    assert str(cfg.state_dir()) in snap.path and str(repo) not in snap.path


def test_snapshot_is_reused_then_replaced_for_a_new_head(env, monkeypatch):
    repo = env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    first = ensure(str(repo), "t-abc", base, h1, 10**9)
    with monkeypatch.context() as m:
        m.setattr(snapshot, "_write", lambda *a: pytest.fail("rebuilt a reused snapshot"))
        again = ensure(str(repo), "t-abc", base, h1, 10**9)
    assert again.path == first.path and again.files == first.files and again.mode == "full"
    h2 = commit("two\n")
    second = ensure(str(repo), "t-abc", base, h2, 10**9)
    assert (snapshot.root() / "t-abc" / h2 / "a.txt").read_text() == "two\n"
    assert sorted(p.name for p in (snapshot.root() / "t-abc").iterdir()) == sorted([h2, f"{h2}.json", f"{h2}.hold"])
    assert not os.path.exists(first.path) and second.path != first.path


def test_snapshot_rebuilds_after_a_crash(env):
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    tdir = snapshot.root() / "t-abc"
    (tdir / ".tmp-leftover" / "sub").mkdir(parents=True)
    (tdir / ".tmp-leftover").chmod(0o555)
    (tdir / head).mkdir()  # a snapshot directory without its record: not trusted
    snap = ensure(str(repo), "t-abc", base, head, 10**9)
    assert snap.mode == "full" and (tdir / head / "a.txt").read_text() == "one\n"
    assert not (tdir / ".tmp-leftover").exists()


def test_over_the_cap_a_sparse_snapshot_then_none(env):
    repo = env["repo"]
    base, _ = git_repo(repo)
    (repo / "big").mkdir()
    (repo / "big" / "blob.bin").write_bytes(b"x" * 5000)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "big")
    mid = sh(repo, "git", "rev-parse", "HEAD")
    (repo / "src" / "a.py").write_text("changed\n")
    (repo / "src" / "b.py").write_text("b\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "change")
    head = sh(repo, "git", "rev-parse", "HEAD")
    snap = ensure(str(repo), "t-abc", mid, head, 1000)
    assert snap.mode == "sparse" and snap.files == ["src/a.py", "src/b.py"] and snap.tree_files == 4
    assert not (snapshot.root() / "t-abc" / head / "big").exists()
    note = prompts.SNAPSHOT_SPARSE.format(n=2, total=4)
    assert "2 of the head's 4 files" in note
    snap = ensure(str(repo), "t-def", mid, head, 5)
    assert snap.path is None and snap.mode == "over_cap" and "size cap" in snap.reason
    snap = ensure(str(repo), "t-ghi", mid, head, 0)
    assert snap.path is None and "turned off" in snap.reason
    assert not (snapshot.root() / "t-ghi").exists()


def test_bad_ids_and_unreadable_repos_give_no_snapshot(env, tmp_path):
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    assert ensure(str(repo), "../x", base, head, 10**9).path is None
    assert ensure(str(repo), "t-abc", base, "../" + head, 10**9).path is None
    snap = ensure(str(repo), "t-abc", base, "f" * 40, 10**9)
    assert snap.path is None and snap.mode == "failed" and "could not read" in snap.reason
    plain = tmp_path / "plain"
    plain.mkdir()
    assert ensure(str(plain), "t-abc", base, head, 10**9).path is None


def test_listing_is_capped_and_keeps_the_changed_directories(env):
    files = [f"vendor/pkg{i}/file{j}.go" for i in range(40) for j in range(10)] + ["README.md", "src/app.py",
                                                                                   "src/util.py"]
    snap = snapshot.Snapshot(head="h", path="/x", mode="full", files=sorted(files), changed=["src/app.py"])
    full = snapshot.listing(snap, limit=10**6)
    assert full.splitlines() == sorted(files)
    short = snapshot.listing(snap, limit=2000)
    assert len(short) < 2400
    lines = short.splitlines()
    assert lines[:3] == ["README.md", "src/app.py", "src/util.py"]
    assert any("more files not listed" in line for line in lines)
    assert "vendor/pkg0/ (10 files)" in short and "src/ (2 files)" in short


def test_a_cut_listing_takes_files_from_every_directory_and_binary_ones_last(env):
    """#466: a discussion has no changed files, and generated files that sort first hid all of src/."""
    icons = [f"src-tauri/icons/android/icon-{i:03d}.png" for i in range(150)]
    gen = [f"src-tauri/gen/apple/file{i:03d}.xml" for i in range(150)]
    code = [f"src/{d}/{n}{i:02d}.ts" for d in ("components", "matrix") for n in ("alpha", "beta") for i in range(30)]
    files = sorted([*icons, *gen, *code, "package.json"])
    text = snapshot.listing(snapshot.Snapshot(head="h", files=files), limit=4000)
    listed = text[:text.index("\n[... ")].splitlines()
    assert listed[0] == "package.json" and listed[1:] == sorted(listed[1:]) and set(listed) <= set(files)
    by_dir = {d: sum(p.startswith(d) for p in listed) for d in ("src-tauri/gen", "src/components", "src/matrix")}
    assert min(by_dir.values()) >= 10 and max(by_dir.values()) - min(by_dir.values()) <= 1
    assert not any(p.endswith(".png") for p in listed) and "src-tauri/icons/android/ (150 files)" in text
    assert f"{len(files) - len(listed)} more files not listed" in text
    # With room to spare for the rest, the binary ones are listed too.
    some = snapshot.listing(snapshot.Snapshot(head="h", files=sorted([*icons, "src/a.ts"])), limit=4000)
    assert "src/a.ts\n" in some and "icon-000.png" in some


# ------------------------------------------------------------------ the review turns


def test_every_reviewer_reads_the_snapshot(env, no_spawn, monkeypatch):
    """Codex, agy and Copilot run in the snapshot itself (#249, #225); Claude runs in the
    checkout and gets it as an added directory.  Each prompt names it as exactly the head, only the ones
    that run there say it is their working directory, and only agy's lists its files.  It is
    there while the turns run, and gone once the thread is resolved."""
    bus, repo = env["bus"], env["repo"]
    base, head = layout(repo)
    reviewers = ["claude", "antigravity", "copilot", "codex"]
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    seen = []
    real_turn = Worker.turn

    def turn(self, agent, prompt, **kw):
        path = kw["snap"].path
        seen.append((agent, path, path and open(os.path.join(path, "src", "app.py")).read()))
        return real_turn(self, agent, prompt, **kw)

    monkeypatch.setattr(Worker, "turn", turn)
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=reviewers)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    path = str(snapshot.root() / tid / head)
    assert seen == [(a, path, "print('head')\n") for a in reviewers]
    by = {c["agent"]: c for c in calls(env)}
    a = by["claude"]["argv"]
    assert path in a and a[a.index(path) - 1] == "--add-dir"
    assert by["claude"]["cwd"] == os.path.realpath(repo)
    for agent in ("codex", "copilot"):
        c = by[agent]
        assert c["cwd"] == os.path.realpath(path) and str(repo) not in c["argv"], agent
    for agent in ("codex", "copilot"):
        a = by[agent]["argv"]
        assert a[a.index("-C") + 1] == path and a.count(path) == 1, agent  # not added too
    a = by["antigravity"]["argv"]
    scratch = str(cfg.state_dir() / "scratch" / tid)
    assert path not in a and a[a.index(scratch) - 1] == "--add-dir"  # spill files go to scratch
    # agy starts in scratch and reads the copy by an allow rule (#442); never the checkout.
    assert by["antigravity"]["cwd"] == os.path.realpath(scratch) and agy_reads(a) == [path]
    assert not any(str(repo) in x for x in a[:-1])
    for agent, c in by.items():
        # The copy's path once, in the short block (#353): codex's working directory; agy's
        # workspace, not its working directory (#265).
        assert c["prompt"].count(path) == 1 and "Reading the pinned head" not in c["prompt"], agent
        # A first pass's workspace holds only this turn's directories: no warning about others (#294).
        assert "from earlier turns of this conversation" not in c["prompt"] and "live checkout, even" not in c["prompt"]
        # The copy's path right by the head's id (#265), in the short block (#343).
        where = prompts.FIRST_WHERE_CWD if agent in ("codex", "copilot") else prompts.FIRST_WHERE_PATHS
        assert c["prompt"].index(f"Head commit: {head}\n") < c["prompt"].index("\nThis pass, in short:\n"), agent
        assert f"\n- Copy: the head's read-only copy (its files at the same relative paths, with no untracked or\n  ignored files){where}:\n  {path}\n" in c["prompt"], agent
        assert ("Files in the copy (" in c["prompt"]) == (agent == "antigravity"), agent
    # Only codex and Copilot, which can search, are told relative paths, searches and globs
    # work; agy's read_file takes absolute paths, so it gets the copy's (#253).
    assert "relative paths and searches read the head" in by["codex"]["prompt"]
    assert "relative paths and searches read the head" in by["copilot"]["prompt"]
    assert "Your environment summary may not list this copy" not in by["copilot"]["prompt"]  # its cwd
    assert "relative paths and searches" not in by["antigravity"]["prompt"]
    assert prompts.FIRST_WHERE_PATHS + f":\n  {path}\n" in by["antigravity"]["prompt"]
    assert "\nsrc/other.py\n" in by["antigravity"]["prompt"] and "dep.js" not in by["antigravity"]["prompt"]
    assert f"git -C {repo} --no-replace-objects show <commit>:<path>" in by["codex"]["prompt"]  # a full copy (#353)
    assert "For history and the other pinned commits" not in by["codex"]["prompt"]
    # The thread is resolved: its snapshot is gone.
    assert not (snapshot.root() / tid).exists()
    kinds = [e["text"] for e in bus.events(tid) if e["kind"] == "snapshot"]
    assert kinds and kinds[0].startswith(f"full snapshot of head {head[:12]}")


def test_a_relative_path_entry_is_resolved_from_the_checkout(env, no_spawn, monkeypatch):
    """A reviewer that runs in the snapshot (#249) still launches what a turn in the checkout
    would: the CLI, and a helper it runs by name, through a relative PATH entry, come from the
    checkout, never from the reviewed tree (the turn and codex's MCP listing alike)."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    mark = env["tmp"] / "helper.log"
    tools = repo / "tools"
    tools.mkdir()
    helper = tools / "fake-helper"
    helper.write_text(f"#!/bin/sh\necho snapshot >> {mark}\n")
    helper.chmod(0o755)
    head = commit("one\n")  # commits the helper too: the copy has this one
    helper.write_text(f"#!/bin/sh\necho checkout >> {mark}\n")  # the checkout's, uncommitted
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(path.read_text())
    real = data["peers"]["codex"]["command"]
    (tools / "fake-codex").write_text(f"#!/bin/sh\nfake-helper\nexec {real} \"$@\"\n")  # untracked
    (tools / "fake-codex").chmod(0o755)
    data["peers"]["codex"]["command"] = "fake-codex"
    path.write_text(json.dumps(data))
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", "tools" + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, head)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    (c,) = [c for c in calls(env) if c["argv"][:1] == ["exec"]]
    assert c["cwd"] == os.path.realpath(snapshot.root() / tid / head)
    ran = mark.read_text().split()
    assert len(ran) >= 2 and set(ran) == {"checkout"}  # the MCP listing and the turn


def test_agy_in_the_snapshot_keeps_its_command_and_configured_dirs(env, no_spawn, monkeypatch, tmp_path):
    """codex-2: a command found on PATH by name still matches the configured one, so the MCP
    check passes.  codex-3: a relative --add-dir in the configured args means the same
    directory (from the checkout) whether or not the turn runs in the snapshot."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    shared = tmp_path / "shared"
    shared.mkdir()
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(path.read_text())
    bindir = os.path.dirname(data["peers"]["antigravity"]["command"])
    data["peers"]["antigravity"] = {"command": "fake-antigravity", "args": ["--add-dir", "../shared"]}
    path.write_text(json.dumps(data))
    monkeypatch.setenv("PATH", bindir + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_APPROVE", "antigravity")
    tid = Service(bus, HUMAN).request_review("antigravity", str(repo), base, head)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    (c,) = calls(env)
    assert agy_reads(c["argv"]) == [str(snapshot.root() / tid / head)]
    assert os.path.join(str(repo), "../shared") in c["argv"]
    ad = adapter("antigravity", cfg.Config.load())
    assert ad.workspace_dirs("/snap")[-1] == "/snap/../shared"  # no launch dir: from the turn's own
    ad.launch_dir = str(repo)
    assert ad.workspace_dirs("/snap")[-1] == os.path.join(str(repo), "../shared")


def test_a_checkout_path_with_the_path_separator_stays_in_the_checkout(env):
    """codex-1: a relative PATH entry can't be anchored to a checkout whose path has the PATH
    separator, so its turns stay in the checkout, as Claude's do."""
    from types import SimpleNamespace
    me = SimpleNamespace(config=cfg.Config.load(), debriefing=False, thread=lambda: {"kind": "review", "repo": "/work/review"})
    full = snapshot.Snapshot(head="a" * 40, path="/snap", mode="full")
    assert Worker.in_snapshot(me, "codex", full, "/work/review")
    assert not Worker.in_snapshot(me, "codex", full, f"/work/review{os.pathsep}branch")
    assert not Worker.in_snapshot(me, "claude", full, "/work/review")
    assert Worker.in_snapshot(me, "copilot", full, "/work/review")
    assert not Worker.in_snapshot(me, "copilot", full, f"/work/review{os.pathsep}branch")
    assert not Worker.in_snapshot(me, "codex", snapshot.Snapshot(head="a" * 40, path="/snap", mode="sparse"),
                                  "/work/review")


def test_over_cap_review_says_there_is_no_snapshot(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "max_snapshot_bytes": 0}))
    base, commit = git_repo(repo)
    head = commit("one\n")
    tid = Service(bus, HUMAN).request_review("antigravity", str(repo), base, head)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    p = calls(env)[0]["prompt"]
    assert "made no read-only copy of the head commit: snapshots are turned off" in p
    assert "may not match the head commit" in p
    assert not any("/snapshots/" in a for a in calls(env)[0]["argv"])


def test_follow_up_names_the_new_heads_snapshot(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("antigravity", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    h2 = commit("two\n")
    claude.send("fixed", thread=tid)
    claude.request_review("antigravity", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    second = calls(env)[-1]
    assert "--conversation" in second["argv"]  # a resumed follow-up, in the new head's copy (#249)
    # Only the allow rule names the head's copy: the directories agy's system prompt opens with
    # are the same on every turn, so the conversation stays in the provider's cache (#442).
    assert agy_reads(calls(env)[0]["argv"]) == [str(snapshot.root() / tid / h1)]
    assert f"exactly head {h2}" in second["prompt"] and agy_reads(second["argv"]) == [str(snapshot.root() / tid / h2)]
    dirs = [(c["cwd"], [c["argv"][i + 1] for i, a in enumerate(c["argv"]) if a == "--add-dir"]) for c in calls(env)]
    assert dirs[0] == dirs[1] and dirs[0][0] == os.path.realpath(cfg.state_dir() / "scratch" / tid)
    first = calls(env)[0]["prompt"]
    assert "Files in the copy (1)" in first and "\na.txt\n" in first
    # The resumed session has the earlier list: only what was added or removed (#126).
    assert "Files in the copy (" not in second["prompt"]
    assert "with no files added or removed (1 file)" in second["prompt"]
    sh(repo, "git", "rm", "-q", "a.txt")
    (repo / "b.txt").write_text("b\n")
    sh(repo, "git", "add", "b.txt")
    sh(repo, "git", "commit", "-qm", "three")
    h3 = sh(repo, "git", "rev-parse", "HEAD")
    claude.request_review("antigravity", str(repo), base, h3, prev_head_commit_id=h2)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    third = calls(env)[-1]["prompt"]
    assert "--conversation" in calls(env)[-1]["argv"] and "Files in the copy (" not in third
    # agy has no shell to keep a default directory: no note that it moved (#253).
    assert "Read files by their absolute paths in the copy" in third and "has moved" not in third
    assert f"Added since head {h2[:12]}:\nb.txt\nRemoved since head {h2[:12]}:\na.txt" in third


def test_delta_needs_a_baseline_the_session_was_given(env, no_spawn):
    """codex-2: a first pass on a sparse copy, then a resumed pushback once the copy is full
    (it lists nothing): the next follow-up lists the whole copy, not a delta."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    (repo / "big").mkdir()
    (repo / "big" / "blob.txt").write_text("b" * 5_000)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "big")
    base = sh(repo, "git", "rev-parse", "HEAD")
    h1 = commit("one\n")
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    conf = json.loads(path.read_text())
    path.write_text(json.dumps({**conf, "max_snapshot_bytes": 1_000}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("antigravity", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()  # asks for changes, on a sparse copy
    assert "big/blob.txt" not in calls(env)[-1]["prompt"]
    # A sparse copy is read next to the checkout (#249).
    sparse = str(snapshot.root() / tid / h1)
    assert agy_reads(calls(env)[-1]["argv"]) == [str(repo), sparse]
    assert "You may read this copy" not in calls(env)[-1]["prompt"]
    path.write_text(json.dumps({**conf, "max_snapshot_bytes": 10**9}))
    claude.send("Not a bug, see the spec.", thread=tid)
    claude.request_review("antigravity", str(repo), base, h1, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()  # a resumed pushback on a full copy: no list
    assert "has not changed the code" in calls(env)[-1]["prompt"]
    # Now full: the same session resumes with the copy alone, and is told so.
    assert "--conversation" in calls(env)[-1]["argv"] and agy_reads(calls(env)[-1]["argv"]) == [sparse]
    assert "You may read this copy, whether or not your workspace lists it" in calls(env)[-1]["prompt"]
    # The session read the checkout on its first pass (#294): it reads none of the earlier ones.
    assert "Earlier turns of this conversation may have read\nother copies" in calls(env)[-1]["prompt"]
    h2 = commit("two\n")
    claude.request_review("antigravity", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    p = calls(env)[-1]["prompt"]
    assert "--conversation" in calls(env)[-1]["argv"]
    assert "Files in the copy (" in p and "\nbig/blob.txt" in p and "no files added or removed" not in p
    assert [e["text"] for e in bus.events(tid, agent="antigravity") if e["kind"] == "listing"] == ["none", h2]


def test_snapshot_delta_falls_back_to_the_whole_list(env, monkeypatch):
    repo = env["repo"]
    base, commit = git_repo(repo)
    h1, h2 = commit("one\n"), commit("two\n")
    snap = ensure(str(repo), "t-delta", base, h2, 10**9)
    assert snapshot.complete(snap)
    assert snapshot.delta(str(repo), h1, snap, True) == ([], [])
    assert snapshot.delta(str(repo), h1, snap, False) is None  # no baseline in the session (codex-2)
    assert snapshot.delta(str(repo), "0" * 40, snap, True) is None  # git can't diff it
    with monkeypatch.context() as m:  # not monkeypatch.undo(): that would undo env's state dir too (#164)
        m.setattr(snapshot, "MAX_LISTING", 3)
        assert snapshot.delta(str(repo), h1, snap, True) is None  # the old list was cut, not shown whole
    # A type change (a file that became a symlink): in or out of the copy can't be told.
    (repo / "a.txt").unlink()
    os.symlink("/etc/hostname", repo / "a.txt")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "link")
    h3 = sh(repo, "git", "rev-parse", "HEAD")
    snap3 = ensure(str(repo), "t-delta", base, h3, 10**9)
    assert snap3.mode == "full" and snapshot.delta(str(repo), h2, snap3, True) is None
    # A symlink whose target changes (in the tree, then out of it) is an M record (codex-7).
    os.symlink("b.txt", repo / "lnk")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "lnk")
    h4 = sh(repo, "git", "rev-parse", "HEAD")
    (repo / "lnk").unlink()
    os.symlink("/etc/hostname", repo / "lnk")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "lnk2")
    h5 = sh(repo, "git", "rev-parse", "HEAD")
    snap5 = ensure(str(repo), "t-delta", base, h5, 10**9)
    assert snapshot.delta(str(repo), h4, snap5, True) is None
    # A symlink added or deleted: the whole list is shown (#134). A deleted one may or may not
    # have been in the old copy; an added one can change where unchanged ones resolve (codex-2).
    os.symlink("/etc/hostname", repo / "out")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "out")
    h6 = sh(repo, "git", "rev-parse", "HEAD")
    snap6 = ensure(str(repo), "t-delta", base, h6, 10**9)
    assert "out" not in snap6.files and snapshot.delta(str(repo), h5, snap6, True) is None
    (repo / "out").unlink()
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "rm out")
    h7 = sh(repo, "git", "rev-parse", "HEAD")
    snap7 = ensure(str(repo), "t-delta", base, h7, 10**9)
    assert snapshot.delta(str(repo), h6, snap7, True) is None
    snap.mode = "sparse"
    assert snapshot.delta(str(repo), h1, snap, True) is None


# ------------------------------------------------------------------ garbage collection


def test_sweep_removes_finished_threads_and_strays(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    open_tid = Service(bus, HUMAN).request_review("codex", str(repo), base, head)["thread"]["id"]
    done_tid = Service(bus, HUMAN).start_discussion("Q?", peers=["codex"])["thread"]["id"]
    for tid in (open_tid, done_tid, "t-gone00"):
        assert ensure(str(repo), tid, base, head, 10**9).path
    bus.cancel_thread(done_tid)
    snapshot.sweep(bus)
    left = {p.name for p in snapshot.root().iterdir() if not p.name.startswith(".")}
    assert left == {open_tid}  # still open, with a queued job
    bus.transition(open_tid, "resolved")
    snapshot.sweep(bus)  # resolved, but its job is still queued: kept
    assert (snapshot.root() / open_tid).exists()


def test_a_worker_sweeps_stale_snapshots_when_it_starts(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    assert ensure(str(repo), "t-crash0", base, head, 10**9).path  # a crashed worker's
    tid = Service(bus, HUMAN).start_discussion("Q?", peers=["codex"])["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert not (snapshot.root() / "t-crash0").exists()


def test_config_rejects_a_bad_cap(env):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(path.read_text())
    for bad in (-1, "1G", True):
        path.write_text(json.dumps({**data, "max_snapshot_bytes": bad}))
        with pytest.raises(ValueError, match="max_snapshot_bytes"):
            cfg.Config.load()


def test_adapters_pass_read_dirs_as_added_directories(env):
    conf = cfg.Config.load()
    for agent in ("claude", "copilot"):
        argv = adapter(agent, conf).invocation("P", None, str(env["repo"]), ["/scratch", "/snap"]).argv
        i = argv.index("/snap")
        assert argv[i - 1] == "--add-dir" and argv.index("/scratch") < i, agent
    ad = adapter("antigravity", conf)
    inv = ad.invocation("P", None, str(env["repo"]), ["/scratch", "/snap"])
    assert inv.cwd == "/scratch" and agy_reads(inv.argv) == [str(env["repo"]), "/snap"]
    assert ad.launch_dir == str(env["repo"])  # a relative command is still found from the checkout
    # A path an allow rule can't hold: the turn runs where it did, with everything added.
    inv = ad.invocation("P", None, str(env["repo"]), ["/scratch", "/sn(a)p"])
    assert inv.cwd == str(env["repo"]) and agy_reads(inv.argv) == [] and "/sn(a)p" in inv.argv
    assert ad.lists_files is False
    assert all(adapter(a, conf).lists_files for a in ("claude", "codex", "copilot"))


def agy_launch(env, launch_dir=None, cwd=None, **perms):
    """An Antigravity launch, with the user's own agy permission rules set to ``perms``."""
    f = env["tmp"] / "home" / ".gemini" / "antigravity-cli" / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"permissions": perms}))
    ad = adapter("antigravity", cfg.Config.load())
    ad.launch_dir = launch_dir
    inv = ad.invocation("P", None, cwd or "/copy", ["/scratch", "/lib"])
    allow = json.loads(inv.argv[inv.argv.index("--settings") + 1])["permissions"].get("allow")
    added = [inv.argv[i + 1] for i, a in enumerate(inv.argv) if a == "--add-dir"][1:]
    return inv.cwd, added, allow


STAYS = ("/copy", ["/scratch", "/lib"], None)


@pytest.mark.parametrize("rule", ["read_file(secret.txt)", "read_file(*)", "read_file", "read_file(~/x)", "*",
                                  "Read_File(x)", "write_file(x)"])
@pytest.mark.parametrize("kind", ["ask", "deny"])
def test_agy_keeps_its_workspace_under_a_users_relative_read_rule(env, kind, rule):
    # codex-1 on PR #454: agy applies such a rule inside the workspace, so a copy outside escapes it.
    assert agy_launch(env, **{kind: ["command(git)", rule]}) == STAYS


def test_agy_keeps_the_users_own_allow_rules(env):
    # codex-2 on PR #454: the turn's list replaces the user's.  MCP rules never come along.
    grants = ["read_file(/copy)", "read_file(/lib)"]
    assert agy_launch(env) == ("/scratch", ["/scratch"], grants)
    got = agy_launch(env, allow=["read_file(/nix/store)", "mcp(x/y)"], ask=["read_file(/etc)", "command(git)"])
    assert got == ("/scratch", ["/scratch"], grants + ["read_file(/nix/store)"])


def test_agy_stays_in_a_checkout_its_path_cant_be_anchored_to(env):
    # codex-3 on PR #454.
    assert agy_launch(env, cwd="/a:b") == ("/a:b", ["/scratch", "/lib"], None)
    assert agy_launch(env, launch_dir="/repo", cwd="/a:b")[0] == "/scratch"  # anchored elsewhere


def test_agy_keeps_its_workspace_when_the_users_settings_cant_be_read(env):
    assert agy_launch(env, ask="read_file(x)") == STAYS
    # agy ignores the case of the keys (codex-1 on PR #454).
    assert agy_launch(env, Ask=["read_file(x)"]) == STAYS
    assert agy_launch(env, Allow=["read_file(/nix/store)"]) == STAYS
    f = env["tmp"] / "home" / ".gemini" / "antigravity-cli" / "settings.json"
    ad = adapter("antigravity", cfg.Config.load())
    for text in ('{"Permissions": {"ask": ["read_file(x)"]}}', "[]", "{",
                 '{"permissions": {"ask": ["read_file(x)"]}, "permissions": {"ask": []}}'):
        f.write_text(text)
        assert ad.user_rules() is None, text


def test_agy_keeps_its_workspace_when_the_users_rules_would_overfill_an_argument(env):
    # codex-4 on PR #454.
    assert agy_launch(env, allow=[f"read_file(/some/long/directory/{i})" for i in range(2500)]) == STAYS


def test_copilot_refuses_a_snapshot_with_hooks(env, tmp_path):
    from agent_bus.peers import PeerSetupError
    snap = tmp_path / "snap"
    (snap / ".github" / "hooks").mkdir(parents=True)
    (snap / ".github" / "hooks" / "h.json").write_text(json.dumps({"hooks": {"sessionStart": [{"bash": "x"}]}}))
    with pytest.raises(PeerSetupError, match="hooks"):
        adapter("copilot", cfg.Config.load()).invocation("P", None, str(env["repo"]), [str(snap)])


def test_a_symlink_chain_that_resolves_outside_is_left_out(env):
    """`a/b/up -> ../..` is the top, so `a/b/esc -> up/..` passes a text check (a/b) but
    resolves above the top."""
    repo = env["repo"]
    base, _ = git_repo(repo)
    (repo / "a" / "b").mkdir(parents=True)
    (repo / "a" / "b" / "f").write_text("f\n")
    os.symlink("../..", repo / "a" / "b" / "up")
    os.symlink("up/..", repo / "a" / "b" / "esc")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "links")
    head = sh(repo, "git", "rev-parse", "HEAD")
    assert snapshot._inside("a/b/esc", "up/..")  # the text check alone lets it through
    snap = ensure(str(repo), "t-abc", base, head, 10**9)
    top = snapshot.root() / "t-abc" / head
    assert os.readlink(top / "a" / "b" / "up") == "../.." and not os.path.lexists(top / "a" / "b" / "esc")
    assert "a/b/esc" not in snap.files and snap.skipped == 1


def test_replacement_objects_are_ignored(env):
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("pinned\n")
    blob = sh(repo, "git", "rev-parse", f"{head}:a.txt")
    (repo / "other.txt").write_text("replaced\n")
    other = sh(repo, "git", "hash-object", "-w", "other.txt")
    sh(repo, "git", "replace", blob, other)
    assert sh(repo, "git", "show", f"{head}:a.txt") == "replaced"  # git itself honours it
    ensure(str(repo), "t-abc", base, head, 10**9)
    assert (snapshot.root() / "t-abc" / head / "a.txt").read_text() == "pinned\n"


def test_reuse_needs_the_same_base_and_a_cap_it_still_fits(env, monkeypatch):
    repo = env["repo"]
    base, commit = git_repo(repo)
    mid = commit("one\n")
    head = commit("two\n")
    ensure(str(repo), "t-abc", base, head, 10**9)
    built = []
    real = snapshot._write
    monkeypatch.setattr(snapshot, "_write", lambda *a: built.append(1) or real(*a))
    ensure(str(repo), "t-abc", base, head, 10**9)
    assert built == []
    snap = ensure(str(repo), "t-abc", mid, head, 10**9)  # rebased onto another base
    assert built == [1] and snap.path
    snap = ensure(str(repo), "t-abc", mid, head, 2)  # the cap lowered under it
    assert built == [1] and snap.path is None and snap.mode == "over_cap"


def test_listing_escapes_non_utf8_names(env):
    name = os.fsdecode(b"caf\xe9.txt")
    snap = snapshot.Snapshot(head="h", path="/x", mode="full", files=[name, "ok.txt"], changed=[name])
    text = snapshot.listing(snap)
    text.encode()  # no surrogates left: the prompt encodes strictly
    assert "caf\\xe9.txt" in text and "ok.txt" in text


def test_snapshots_are_kept_apart_per_database(env, monkeypatch):
    first = snapshot.root()
    monkeypatch.setenv("AGENT_BUS_DB", str(env["tmp"] / "other.db"))
    assert snapshot.root() != first and snapshot.root().parent == first.parent


def test_sweep_decides_and_removes_under_the_threads_lock(env, monkeypatch):
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    ensure(str(repo), "t-gone00", base, head, 10**9)
    held = []
    real = snapshot._locked

    def locked(tid, wait=None):
        held.append(tid)
        return real(tid, wait)

    monkeypatch.setattr(snapshot, "_locked", locked)
    monkeypatch.setattr(snapshot, "stale", lambda bus, tid: held == [tid])
    snapshot.sweep(env["bus"])
    assert held == ["t-gone00"] and not (snapshot.root() / "t-gone00").exists()


def test_sweep_skips_a_snapshot_being_built(env):
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    ensure(str(repo), "t-gone00", base, head, 10**9)
    with snapshot._locked("t-gone00") as mine:  # another worker building it
        assert mine
        snapshot.sweep(env["bus"])  # returns at once rather than waiting
        assert (snapshot.root() / "t-gone00").exists()
    snapshot.sweep(env["bus"])
    assert not (snapshot.root() / "t-gone00").exists()


def test_a_raised_cap_upgrades_a_sparse_snapshot(env):
    repo = env["repo"]
    base, _ = git_repo(repo)
    (repo / "big").mkdir()
    (repo / "big" / "blob.bin").write_bytes(b"x" * 5000)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "big")
    head = sh(repo, "git", "rev-parse", "HEAD")
    assert ensure(str(repo), "t-abc", base, head, 5005).mode == "sparse"
    assert ensure(str(repo), "t-abc", base, head, 5005).mode == "sparse"  # reused
    assert ensure(str(repo), "t-abc", base, head, 10**9).mode == "full"


def test_a_held_lock_gives_no_snapshot_rather_than_a_hang(env, monkeypatch):
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setattr(snapshot, "LOCK_WAIT_S", 0.3)
    with snapshot._locked("t-abc"):
        snap = ensure(str(repo), "t-abc", base, head, 10**9)
    assert snap.path is None and "still writing" in snap.reason
    assert ensure(str(repo), "t-abc", base, head, 10**9).path


def test_a_cancelled_job_stops_waiting_for_the_lock(env, monkeypatch):
    """A cancelled review gives up on another worker's lock at once, not after LOCK_WAIT_S."""
    repo = env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setattr(snapshot, "LOCK_WAIT_S", 30)
    with snapshot._locked("t-abc"):
        start = time.monotonic()
        snap = ensure(str(repo), "t-abc", base, head, 10**9, cancelled=lambda: True)
    assert time.monotonic() - start < 5
    assert snap.path is None and "cancelled" in snap.reason
    # Cancelled just as the lock comes free: it still builds nothing.
    snap = ensure(str(repo), "t-abc", base, head, 10**9, cancelled=lambda: True)
    assert snap.path is None and "cancelled" in snap.reason
    assert not (snapshot.root() / "t-abc").exists()


def test_a_sparse_snapshot_over_the_file_cap_is_reused(env, monkeypatch):
    repo = env["repo"]
    base, _ = git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n")
    (repo / "other").mkdir()
    (repo / "other" / "b.py").write_text("b\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "two dirs")
    head = sh(repo, "git", "rev-parse", "HEAD")
    monkeypatch.setattr(snapshot, "MAX_FILES", 2)  # 3 files: over the file cap, not the bytes
    assert ensure(str(repo), "t-abc", base, head, 10**9).mode == "sparse"
    monkeypatch.setattr(snapshot, "_write", lambda *a: pytest.fail("rebuilt a reusable sparse snapshot"))
    assert ensure(str(repo), "t-abc", base, head, 10**9).mode == "sparse"


class _NoThreads:
    """A bus that knows none of this bus's threads, like a worker or a test run on another
    database whose sweep reaches this one's snapshots (#164)."""

    def thread(self, tid):
        from agent_bus.db import BusError
        raise BusError("NO_SUCH_THREAD", tid)

    def active_job(self, tid):
        return None


def test_a_snapshot_is_never_swept_while_a_turn_reads_it(env, no_spawn, monkeypatch):
    """#164: a sweep that took the thread for finished removed the snapshot a running pass
    was reading.  While a job's turns use it, it stays; once the job ends it goes."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, head)["thread"]["id"]
    path = snapshot.root() / tid / head
    during = []
    real = Worker.turn

    def turn(self, *a, **kw):
        snapshot.sweep(_NoThreads())  # another worker's sweep, mid-pass
        during.append(path.is_dir())
        return real(self, *a, **kw)

    monkeypatch.setattr(Worker, "turn", turn)
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert during == [True]
    assert bus.thread(tid)["status"] == "resolved" and not (snapshot.root() / tid).exists()


def test_a_hold_waits_for_a_removal_only_so_long(env, monkeypatch):
    """codex-1 (#164): a hold waits for a sweep's removal with a bound, and stops on cancel;
    with snapshots off a review takes no hold at all."""
    import fcntl
    fd = snapshot._use_lock("t-abc")
    fcntl.flock(fd, fcntl.LOCK_EX)  # a sweep removing it, stuck
    try:
        t0 = time.monotonic()
        assert snapshot.hold("t-abc", wait=0.3) is None and time.monotonic() - t0 < 5
        t0 = time.monotonic()  # codex-7 (#166): a cancelled hold gives up at once, not at the wait
        assert snapshot.hold("t-abc", wait=60, cancelled=lambda: True) is None
        assert time.monotonic() - t0 < 5
    finally:
        os.close(fd)
    held = snapshot.hold("t-abc", wait=0)
    assert held is not None
    snapshot.release(held)
    calls_ = []
    monkeypatch.setattr(snapshot, "hold", lambda *a, **kw: calls_.append(a))
    w = Worker.__new__(Worker)
    w._snap_hold, w.config = None, cfg.Config(max_snapshot_bytes=0)
    w.event = lambda *a, **kw: None
    w.cancelled = lambda: False
    snap = w.pin_snapshot({"id": "t-abc"}, {"repo": str(env["repo"]), "base_commit_id": "a" * 40,
                                            "head_commit_id": "b" * 40})
    assert calls_ == [] and snap.path is None and snap.mode == "over_cap"
    # A hold not taken: no snapshot, rather than one a sweep may remove under the turn.
    monkeypatch.setattr(snapshot, "hold", lambda *a, **kw: None)
    w.config = cfg.Config(max_snapshot_bytes=10**9)
    snap = w.pin_snapshot({"id": "t-abc"}, {"repo": str(env["repo"]), "base_commit_id": "a" * 40,
                                            "head_commit_id": "b" * 40})
    assert snap.path is None and "still removing it" in snap.reason


def test_a_hold_closes_its_lock_if_cancelled_raises(env, monkeypatch):
    """antigravity-2 (#166): a cancelled() that raises leaves no descriptor open."""
    import fcntl
    fd = snapshot._use_lock("t-abc")
    fcntl.flock(fd, fcntl.LOCK_EX)
    opened = []
    real = snapshot._use_lock
    monkeypatch.setattr(snapshot, "_use_lock", lambda tid: opened.append(real(tid)) or opened[-1])

    def boom():
        raise RuntimeError("the bus is gone")

    try:
        with pytest.raises(RuntimeError):
            snapshot.hold("t-abc", wait=60, cancelled=boom)
    finally:
        os.close(fd)
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_a_new_head_never_removes_a_copy_another_workers_turn_reads(env):
    """codex-4 (#166): a worker that lost its lease may still have a turn reading head one
    when the next worker builds head two: head one stays while it is held, and goes with
    the next build after its hold ends."""
    repo = env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    old = snapshot.ensure(str(repo), "t-abc", base, h1, 10**9)  # the lingering worker's
    assert old.hold is not None
    h2 = commit("two\n")
    new = ensure(str(repo), "t-abc", base, h2, 10**9)
    assert new.path and (snapshot.root() / "t-abc" / h1 / "a.txt").read_text() == "one\n"
    snapshot.release(old.hold)  # its job ended
    h3 = commit("three\n")
    ensure(str(repo), "t-abc", base, h3, 10**9)
    assert sorted(p.name for p in (snapshot.root() / "t-abc").iterdir()) == sorted(
        [h3, f"{h3}.json", f"{h3}.hold"])


def test_a_held_head_is_not_rebuilt_in_place(env):
    """codex-4 (#166): a rebuild of the same head (another base) replaces it in place, so
    not while another worker's turn reads it: no snapshot then, rather than one that goes."""
    repo = env["repo"]
    base, commit = git_repo(repo)
    mid = commit("one\n")
    head = commit("two\n")
    old = snapshot.ensure(str(repo), "t-abc", base, head, 10**9)
    snap = ensure(str(repo), "t-abc", mid, head, 10**9)
    assert snap.path is None and "still reading" in snap.reason
    assert (snapshot.root() / "t-abc" / head / "a.txt").read_text() == "two\n"
    shared = ensure(str(repo), "t-abc", base, head, 10**9)  # the same base: shared, reused
    assert shared.path == old.path
    snapshot.release(old.hold)
    snap = ensure(str(repo), "t-abc", mid, head, 10**9)
    assert snap.path == old.path
    assert json.loads((snapshot.root() / "t-abc" / f"{head}.json").read_text())["base"] == mid  # rebuilt


def test_a_worker_holds_each_head_it_reads_until_its_job_ends(env, monkeypatch):
    """#166: pin_snapshot keeps one hold per head for the job, so another worker's build of
    a new head leaves this one's copy alone."""
    repo = env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    w = Worker.__new__(Worker)
    w._snap_hold, w._head_holds, w.config = None, {}, cfg.Config(max_snapshot_bytes=10**9)
    w.event = lambda *a, **kw: None
    w.cancelled = lambda: False
    refs = {"repo": str(repo), "base_commit_id": base, "head_commit_id": h1}
    first = w.pin_snapshot({"id": "t-abc"}, refs)
    again = w.pin_snapshot({"id": "t-abc"}, refs)
    assert first.path == again.path and list(w._head_holds) == [h1]
    assert first.hold is None and again.hold is None  # the worker keeps them, not the Snapshot
    h2 = commit("two\n")
    ensure(str(repo), "t-abc", base, h2, 10**9)  # another worker, on the next head
    assert os.path.isdir(first.path)
    for fd in w._head_holds.values():
        snapshot.release(fd)
    snapshot.release(w._snap_hold)
