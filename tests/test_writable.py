"""#17 stage 2, PR 1: the writable-participant substrate (docs/design/writable-participants.md):
the bounded writable root, change workspaces and their sweep, the committer, the job-keyed
publication and the cgroup scope helpers.  No peer turn runs here."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_bus import config as cfg
from agent_bus import snapshot, writable
from agent_bus.db import HUMAN, BusError
from agent_bus.service import Service

# Writable participants are Linux-only (O_PATH, cgroup v2 scopes, /proc/self/mountinfo).
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="writable participants are Linux-only")

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def git(repo, *args, **kw):
    return subprocess.run([*GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          **kw).stdout.strip()


def end_jobs(bus, tid):
    """The thread's jobs end, as a worker would end them; the thread stays as it is."""
    with bus.tx():
        bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))


def conf_with(env, **extra):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(path.read_text())
    data.update(extra)
    path.write_text(json.dumps(data))
    return cfg.Config.load()


# ---------------------------------------------------------------- config

@pytest.mark.parametrize("extra, msg", [
    ({"writable_root": "relative/dir", "writable_root_bytes": 1}, "absolute path"),
    ({"writable_root": "/x"}, "needs writable_root_bytes"),
    ({"writable_root_bytes": -1}, "whole number"),
    ({"writable_root_bytes": True}, "whole number"),
])
def test_config_rejects_a_malformed_writable_root(env, extra, msg):
    with pytest.raises(ValueError, match=msg):
        conf_with(env, **extra)


def test_writable_root_is_off_by_default(env):
    conf = cfg.Config.load()
    assert conf.writable_root is None
    with pytest.raises(BusError) as e:
        writable.check_root(conf)
    assert e.value.code == "WRITABLE_ROOT_UNBOUNDED" and "isn't set" in e.value.message


# ---------------------------------------------------------------- the bounded root

def mountinfo(tmp_path, lines):
    p = tmp_path / "mountinfo"
    p.write_text("".join(f"{i} 1 {line}\n" for i, line in enumerate(lines, 30)))
    return str(p)


@pytest.fixture
def fake_root(env, tmp_path, monkeypatch):
    """A writable root directory whose mount, device and size the tests describe."""
    root = tmp_path / "wroot"
    root.mkdir()
    real = os.path.realpath(root)
    devs = {real: 99}
    monkeypatch.setattr(writable, "_dev", lambda p: devs.get(os.path.realpath(p), 1))
    sizes = {real: 1 << 30}
    monkeypatch.setattr(writable, "_statvfs_total", lambda p: sizes[os.path.realpath(p)])

    def mount(*lines):
        monkeypatch.setattr(writable, "MOUNTINFO", mountinfo(tmp_path, lines))
    conf = conf_with(env, writable_root=real, writable_root_bytes=2 << 30)
    return {"root": real, "conf": conf, "mount": mount, "devs": devs, "sizes": sizes}


def refused(conf, checkout=None):
    with pytest.raises(BusError) as e:
        writable.check_root(conf, checkout)
    assert e.value.code == "WRITABLE_ROOT_UNBOUNDED"
    return e.value.message


def test_a_sized_tmpfs_of_its_own_passes(fake_root):
    r = fake_root
    r["mount"]("0:1 / / rw - ext4 /dev/sda1 rw", f"0:99 / {r['root']} rw,nosuid - tmpfs tmpfs rw,size=1048576k,mode=700")
    assert writable.check_root(r["conf"]) == r["root"]


@pytest.mark.parametrize("line, why", [
    (None, "isn't a mount point"),
    ("0:99 / {root} rw - tmpfs tmpfs rw,mode=700", "without size="),
    ("0:99 /some/dir {root} rw - ext4 /dev/sda1 rw", "bind mount of /some/dir"),
    ("0:99 / {root} rw - overlay overlay rw,lowerdir=/a", "filesystem type overlay"),
    ("0:99 / {root} rw - fuse.sshfs host: rw", "filesystem type fuse.sshfs"),
])
def test_a_root_that_isnt_bounded_storage_of_its_own_is_refused(fake_root, line, why):
    r = fake_root
    lines = ["0:1 / / rw - ext4 /dev/sda1 rw"] + ([line.format(root=r["root"])] if line else [])
    r["mount"](*lines)
    assert why in refused(r["conf"])


def test_a_root_mounted_elsewhere_too_or_on_a_shared_device_is_refused(fake_root):
    r = fake_root
    r["mount"]("0:1 / / rw - ext4 /dev/sda1 rw", "0:99 / /dev/shm rw - tmpfs tmpfs rw,size=1g",
               f"0:99 / {r['root']} rw - tmpfs tmpfs rw,size=1g")
    assert "also mounted at /dev/shm" in refused(r["conf"])
    r["mount"]("0:1 / / rw - ext4 /dev/sda1 rw", f"0:99 / {r['root']} rw - tmpfs tmpfs rw,size=1g")
    r["devs"][os.path.realpath("/tmp")] = 99
    assert "same device as /tmp" in refused(r["conf"])


def test_a_root_over_its_configured_size_is_refused(fake_root):
    r = fake_root
    r["mount"](f"0:99 / {r['root']} rw - tmpfs tmpfs rw,size=8g")
    r["sizes"][r["root"]] = 8 << 30
    assert "over writable_root_bytes" in refused(r["conf"])


def test_a_loop_image_must_be_fully_allocated(fake_root, tmp_path, monkeypatch):
    r = fake_root
    image = tmp_path / "img"
    with open(image, "wb") as f:
        f.truncate(64 << 20)  # sparse
    monkeypatch.setattr(writable, "_loop_backing", lambda src: str(image) if src == "/dev/loop3" else None)
    r["mount"](f"7:3 / {r['root']} rw - ext4 /dev/loop3 rw")
    r["devs"][r["root"]] = 99
    assert "sparse loop image" in refused(r["conf"])
    image.write_bytes(b"x" * (1 << 20))  # every block written
    assert writable.check_root(r["conf"]) == r["root"]


def test_a_root_overlapping_agent_bus_state_or_reached_through_a_link_is_refused(env, tmp_path):
    inside = cfg.state_dir() / "w"
    inside.mkdir(parents=True)
    assert "overlaps agent-bus's own directory" in refused(conf_with(env, writable_root=str(inside),
                                                                     writable_root_bytes=1))
    (tmp_path / "real").mkdir()
    (tmp_path / "ln").symlink_to(tmp_path / "real")
    assert "through a symlink" in refused(conf_with(env, writable_root=str(tmp_path / "ln"), writable_root_bytes=1))


def test_the_state_filesystem_is_refused_on_this_host(env, tmp_path):
    """No fakes: a plain directory beside the state is not a mount point."""
    (tmp_path / "plain").mkdir()
    assert "isn't a mount point" in refused(conf_with(env, writable_root=str(tmp_path / "plain"),
                                                      writable_root_bytes=1 << 40))


def _sized_tmpfs():
    """A real tmpfs mount with size= on this host (the per-user runtime directory), if any."""
    run = f"/run/user/{os.getuid()}"
    try:
        ms = writable.mounts()
    except OSError:
        return None
    m = [m for m in ms if m.point == run]
    if m and m[-1].fstype == "tmpfs" and any(o.startswith("size=") for o in m[-1].super_opts):
        return run
    return None


@pytest.mark.skipif(_sized_tmpfs() is None, reason="no sized tmpfs at /run/user/$UID on this host")
def test_a_real_sized_tmpfs_passes_and_its_size_is_checked(env):
    run = _sized_tmpfs()
    total = writable._statvfs_total(run)
    assert writable.check_root(conf_with(env, writable_root=run, writable_root_bytes=total)) == run
    assert "over writable_root_bytes" in refused(conf_with(env, writable_root=run, writable_root_bytes=total - 1))


# ---------------------------------------------------------------- workspaces

@pytest.fixture
def change(env, tmp_path, monkeypatch):
    """A git repo, a change thread on its base, and a writable root the tests accept."""
    bus, repo = env["bus"], env["repo"]
    git(repo, "init", "-q")
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "README.md").write_text("hi\n")
    (repo / "d").mkdir()
    (repo / "d" / "gone.txt").write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    root = tmp_path / "wroot"
    root.mkdir()
    monkeypatch.setattr(writable, "check_root", lambda conf, checkout=None: os.path.realpath(root))
    conf = conf_with(env, writable_root=str(root), writable_root_bytes=1 << 30)
    t = bus.create_thread("change", "a change", ["codex"], HUMAN, repo=str(repo))
    bus.create_job(t["id"], "change", {}, None)

    def make(tid=t["id"]):
        snap = snapshot.ensure(str(repo), tid, base, base, 10**9)
        snapshot.release(snap.hold)
        return writable.make_workspace(bus, conf, tid, str(repo), base, snap)
    return {"bus": bus, "repo": repo, "base": base, "root": root, "conf": conf, "tid": t["id"], "make": make}


def test_a_workspace_is_a_pinned_plain_copy_of_the_base(change):
    c = change
    rec = c["make"]()
    ws = Path(rec["path"])
    assert ws == Path(rec["tdir"]) / "ws" and ws.parent.name.startswith(c["tid"] + "-")
    assert ws.parent.parent == Path(os.path.realpath(c["root"])) / snapshot.root().name
    assert (ws / "README.md").read_text() == "hi\n" and not (ws / ".git").exists()
    assert oct(ws.stat().st_mode & 0o777) == "0o700"
    assert (rec["dev"], rec["ino"]) == writable.pin(str(ws))
    assert rec["repo"] == os.path.realpath(c["repo"]) and rec["gitdir"] == os.path.realpath(c["repo"] / ".git")
    writable.verify_workspace(rec)
    with pytest.raises(BusError, match="already has a workspace"):
        c["make"]()


def test_an_incomplete_base_snapshot_makes_no_workspace(change):
    c = change
    snap = snapshot.Snapshot(head=c["base"], path="/nonexistent", mode="full", skipped=1)
    with pytest.raises(BusError) as e:
        writable.make_workspace(c["bus"], c["conf"], c["tid"], str(c["repo"]), c["base"], snap)
    assert e.value.code == "SNAPSHOT_INCOMPLETE"
    assert c["bus"].workspace(c["tid"]) is None


def test_a_non_colocated_jj_repo_is_unsupported(env, tmp_path):
    d = tmp_path / "jjonly"
    (d / ".jj").mkdir(parents=True)
    with pytest.raises(BusError) as e:
        writable.repo_identity(str(d))
    assert e.value.code == "UNSUPPORTED_VCS"


def test_a_replaced_or_gone_workspace_or_checkout_is_refused_never_followed(change, tmp_path):
    c = change
    rec = c["make"]()
    ws = Path(rec["path"])
    os.rename(ws, ws.with_name("moved"))
    with pytest.raises(BusError) as e:
        writable.verify_workspace(rec)
    assert e.value.code == "WORKSPACE_GONE"
    ws.symlink_to(ws.with_name("moved"))  # the same directory, through a link: replaced
    with pytest.raises(BusError, match="the workspace is replaced"):
        writable.verify_workspace(rec)
    ws.unlink()
    os.rename(ws.with_name("moved"), ws)
    writable.verify_workspace(rec)
    os.rename(c["repo"], tmp_path / "repo2")
    (c["repo"]).mkdir()
    with pytest.raises(BusError, match="the checkout is replaced.*the git directory is"):
        writable.verify_workspace(rec)


def test_sweep_spares_an_open_change_threads_workspace_and_removes_it_once_closed(change):
    """The probe's runs 4 and 6: a sweep removed a workspace held only by the per-head lock.  A
    recorded workspace lives between jobs, so no job, lock or hold is needed to keep it."""
    c = change
    bus, tid = c["bus"], c["tid"]
    rec = c["make"]()
    end_jobs(bus, tid)  # the thread stays open between jobs
    assert bus.active_job(tid) is None
    alien = Path(rec["path"]).parent.parent / "t-alien0"
    (alien / "ws").mkdir(parents=True)  # no record: not agent-bus's to remove
    snapshot.sweep(bus)
    assert Path(rec["path"]).is_dir() and bus.workspace(tid)
    assert alien.is_dir()
    with writable.ws_lock(tid):
        bus.transition(tid, "resolved", ("open", "needs_human"))
        snapshot.sweep(bus)  # a turn or commit holds it: kept
        assert Path(rec["path"]).is_dir()
    snapshot.sweep(bus)
    assert not Path(rec["path"]).exists() and bus.workspace(tid) is None


def test_sweep_never_removes_a_thread_dir_holding_a_recorded_workspace(change):
    """Even if one were under the work root, the snapshot sweep keeps its thread's directory."""
    c = change
    bus, tid = c["bus"], c["tid"]
    rec = c["make"]()
    under = snapshot.work_root() / tid / "ws"
    under.parent.mkdir(parents=True)
    os.rename(rec["path"], under)
    with bus.tx():
        bus.conn.execute("UPDATE workspaces SET path=?, tdir=? WHERE thread_id=?",
                         (os.path.realpath(under), os.path.realpath(under.parent), tid))
    end_jobs(bus, tid)
    snapshot.sweep(bus)
    assert under.is_dir()


def test_removing_a_workspace_never_follows_a_link_in_it(change, tmp_path):
    c = change
    rec = c["make"]()
    ws = Path(rec["path"])
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("k")
    snapshot.remove(ws)
    ws.symlink_to(victim)
    assert writable.remove_workspace(c["bus"], c["tid"])  # its own thread directory, by descriptor
    assert (victim / "keep").read_text() == "k" and not os.path.lexists(rec["tdir"])
    assert c["bus"].workspace(c["tid"]) is None


def test_a_replaced_thread_directory_keeps_its_record_and_is_never_touched(change, tmp_path):
    """codex-1 on #373: only the thread directory agent-bus made (pinned) is ever removed."""
    c = change
    bus, tid = c["bus"], c["tid"]
    rec = c["make"]()
    tdir = Path(rec["tdir"])
    os.rename(tdir, tmp_path / "original")
    tdir.mkdir()
    (tdir / "other").write_text("o")
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    snapshot.sweep(bus)
    snapshot.sweep(bus)
    assert (tdir / "other").read_text() == "o" and (tmp_path / "original" / "ws" / "README.md").exists()
    assert bus.workspace(tid)


def test_a_workspace_moved_out_of_its_thread_directory_is_never_removed(change, tmp_path):
    """codex-1's repro, a rename alone: the thread directory goes, what left it stays."""
    c = change
    bus, tid = c["bus"], c["tid"]
    rec = c["make"]()
    os.rename(rec["path"], tmp_path / "renamed")
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    snapshot.sweep(bus)
    assert (tmp_path / "renamed" / "README.md").exists() and not os.path.lexists(rec["tdir"])
    assert bus.workspace(tid) is None


def test_other_directories_are_never_reused_or_followed(change, tmp_path):
    """codex-2 and codex-10 on #373: agent-bus makes a fresh thread directory itself; a directory
    already under the root is never touched, and a link in place of the bus directory is refused."""
    c = change
    top = Path(os.path.realpath(c["root"])) / snapshot.root().name
    (top / c["tid"] / "ws").mkdir(parents=True)
    (top / c["tid"] / "ws" / "precious").write_text("p")
    rec = c["make"]()
    assert Path(rec["tdir"]).parent == top and Path(rec["tdir"]).name.startswith(c["tid"] + "-")
    assert (top / c["tid"] / "ws" / "precious").read_text() == "p"
    writable.remove_workspace(c["bus"], c["tid"])
    snapshot.remove(top)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    top.symlink_to(elsewhere)
    with pytest.raises(BusError, match="could not be made"):
        c["make"]()
    assert list(elsewhere.iterdir()) == [] and c["bus"].workspace(c["tid"]) is None


def test_a_crash_between_making_the_thread_directory_and_pinning_it_is_recovered(change, monkeypatch):
    """codex-13 on #373: the directory's fresh name was recorded before it was made."""
    c = change
    bus, tid = c["bus"], c["tid"]
    monkeypatch.setattr(bus, "pin_workspace", lambda *a, **kw: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        c["make"]()
    monkeypatch.undo()
    rec = bus.workspace(tid)
    assert rec["tdir_dev"] is None and os.path.isdir(rec["tdir"])
    end_jobs(bus, tid)
    bus.transition(tid, "cancelled")
    snapshot.sweep(bus)
    assert bus.workspace(tid) is None and not os.path.lexists(rec["tdir"])


def test_a_name_collision_or_unpinned_directory_with_content_is_never_removed(change, monkeypatch):
    """codex-13 on #373: only an empty directory at an unpinned record's name is removed."""
    c = change
    bus, tid = c["bus"], c["tid"]
    top = Path(os.path.realpath(c["root"])) / snapshot.root().name
    (top / f"{tid}-{'0' * 32}").mkdir(parents=True)
    (top / f"{tid}-{'0' * 32}" / "keep").write_text("k")
    import uuid as uuid_mod
    monkeypatch.setattr(writable.uuid, "uuid4", lambda: uuid_mod.UUID(int=0))
    with pytest.raises(BusError, match="could not be made"):
        c["make"]()  # mkdir refused: the reservation goes, the directory stays
    assert (top / f"{tid}-{'0' * 32}" / "keep").read_text() == "k" and bus.workspace(tid) is None
    monkeypatch.setattr(bus, "pin_workspace", lambda *a, **kw: (_ for _ in ()).throw(Crash()))
    monkeypatch.setattr(writable.uuid, "uuid4", lambda: uuid_mod.UUID(int=1))
    with pytest.raises(Crash):
        c["make"]()
    monkeypatch.undo()
    rec = bus.workspace(tid)
    (Path(rec["tdir"]) / "someone-elses").write_text("s")  # not empty: not provably the record's
    end_jobs(bus, tid)
    bus.transition(tid, "cancelled")
    snapshot.sweep(bus)
    assert (Path(rec["tdir"]) / "someone-elses").read_text() == "s" and bus.workspace(tid) is None


def test_a_workspace_that_fails_or_crashes_while_being_made_is_cleaned_up(change, monkeypatch):
    c = change
    bus, tid = c["bus"], c["tid"]
    monkeypatch.setattr(snapshot, "copy_writable", lambda src, dest: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(BusError, match="disk full"):
        c["make"]()
    assert bus.workspace(tid) is None
    assert not os.path.lexists(Path(os.path.realpath(c["root"])) / snapshot.root().name / tid)
    monkeypatch.setattr(snapshot, "copy_writable", lambda src, dest: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):  # the worker died mid-copy: record and thread directory stay
        c["make"]()
    rec = bus.workspace(tid)
    assert rec and rec["dev"] is None and os.path.isdir(rec["tdir"])
    with pytest.raises(BusError) as e:
        writable.verify_workspace(rec)
    assert e.value.code == "WORKSPACE_GONE"
    end_jobs(bus, tid)
    bus.transition(tid, "cancelled")
    snapshot.sweep(bus)
    assert bus.workspace(tid) is None and not os.path.lexists(rec["tdir"])


# ---------------------------------------------------------------- the committer

@pytest.fixture
def ws_edit(change):
    c = change
    rec = c["make"]()
    ws = Path(rec["path"])
    (ws / "README.md").write_text("hi\nmore\n")
    (ws / "new.sh").write_text("echo\n")
    (ws / "new.sh").chmod(0o755)
    (ws / "d" / "gone.txt").unlink()
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "x.pyc").write_text("z")
    (ws / "link").symlink_to("README.md")
    (ws / ".gitattributes").write_text("* filter=probe\n*.txt text\n")
    (ws / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    return {**c, "rec": rec, "ws": ws}


def tree(repo, commit):
    out = git(repo, "ls-tree", "-r", commit)
    return {line.split("\t", 1)[1]: line.split()[0] for line in out.splitlines()}


def test_commit_takes_the_workspace_bytes_and_runs_nothing_the_repo_configures(ws_edit, tmp_path):
    c = ws_edit
    repo, ran = c["repo"], tmp_path / "ran"
    for key, value in (("core.fsmonitor", f"touch {ran}"), ("filter.probe.clean", f"touch {ran}; cat"),
                       ("filter.probe.process", f"touch {ran}"), ("diff.external", f"touch {ran}")):
        git(repo, "config", key, value)
    for hook in ("reference-transaction", "pre-commit", "post-commit", "post-index-change"):
        (repo / ".git" / "hooks" / hook).write_text(f"#!/bin/sh\ntouch {ran}\n")
        (repo / ".git" / "hooks" / hook).chmod(0o755)
    commit = writable.build_commit(c["rec"]["gitdir"], c["base"], str(c["ws"]), c["tid"], 1, "codex", 10**9)
    assert writable.create_ref(c["rec"]["gitdir"], f"refs/agent-bus/{c['tid']}/1", commit) == "created"
    summary = writable.diff_summary(c["rec"]["gitdir"], c["base"], commit)
    assert tree(repo, commit) == {".gitattributes": "100644", ".gitignore": "100644", "README.md": "100644",
                                  "link": "120000", "crlf.txt": "100644", "new.sh": "100755"}
    assert subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{commit}:crlf.txt"],
                          capture_output=True).stdout == b"a\r\nb\r\n"
    assert not ran.exists()
    assert git(repo, "log", "-1", "--format=%P%n%an%n%cn%n%s%n%G?", commit).split("\n") == [
        c["base"], "codex via agent-bus", "agent-bus", f"agent-bus change {c['tid']}/1", "N"]
    assert git(repo, "rev-parse", "HEAD") == c["base"] and git(repo, "-c", "core.fsmonitor=false", "status", "--porcelain") == ""
    assert git(repo, "for-each-ref", "--format=%(refname)", "--contains", commit) == f"refs/agent-bus/{c['tid']}/1"
    assert summary["files_changed"] == 6 and summary["deletions"] == 1 and "README.md" in summary["diff_stat"]
    assert writable._read_nofollow(str(c["ws"]), "link") is None


def test_a_hostile_workspace_is_refused_naming_each_problem(ws_edit):
    c = ws_edit
    ws = c["ws"]
    (ws / ".git").mkdir()
    (ws / "sub").mkdir()
    (ws / "sub" / ".JJ").mkdir()
    (ws / "out").symlink_to("/etc/passwd")
    (ws / "up").symlink_to("../elsewhere")
    (ws / "self").symlink_to(".")
    (ws / "chain").symlink_to("self/self/../..")
    os.link(ws / "README.md", ws / "hl")
    os.mkfifo(ws / "fifo")
    (ws / "a\nb").write_text("x")
    with pytest.raises(writable.CaptureRefused) as e:
        writable.build_commit(c["rec"]["gitdir"], c["base"], str(ws), c["tid"], 1, "codex", 10**9)
    assert e.value.code == "WORKSPACE_REFUSED"
    assert sorted(e.value.problems) == sorted([
        ".git: VCS metadata", "sub/.JJ: VCS metadata", "out: symlink out of the workspace",
        "up: symlink out of the workspace", "chain: symlink out of the workspace", "README.md: hardlink",
        "hl: hardlink", "fifo: special file", "'a\\nb': newline in a name"])


def test_a_workspace_past_a_cap_is_too_large(ws_edit, monkeypatch):
    c = ws_edit
    with pytest.raises(writable.CaptureRefused) as e:
        writable.build_commit(c["rec"]["gitdir"], c["base"], str(c["ws"]), c["tid"], 1, "codex", 10)
    assert e.value.code == "WORKSPACE_TOO_LARGE" and "bytes in all" in e.value.message
    monkeypatch.setattr(writable, "MAX_FILES", 2)
    monkeypatch.setattr(writable, "MAX_FILE_BYTES", 4)
    with pytest.raises(writable.CaptureRefused, match="files, over 2.*over 4 bytes|over 4 bytes.*files, over 2"):
        writable.build_commit(c["rec"]["gitdir"], c["base"], str(c["ws"]), c["tid"], 1, "codex", 10**9)


def test_refs_are_agent_bus_only_create_only_and_never_moved(ws_edit):
    c = ws_edit
    gitdir, ref = c["rec"]["gitdir"], f"refs/agent-bus/{c['tid']}/1"
    with pytest.raises(BusError):
        writable.create_ref(gitdir, "refs/heads/main", c["base"])
    one = writable.build_commit(gitdir, c["base"], str(c["ws"]), c["tid"], 1, "codex", 10**9)
    assert writable.create_ref(gitdir, ref, one) == "created"
    assert writable.create_ref(gitdir, ref, one) == "same"
    (c["ws"] / "README.md").write_text("again\n")
    two = writable.build_commit(gitdir, c["base"], str(c["ws"]), c["tid"], 1, "codex", 10**9)
    assert two != one and writable.create_ref(gitdir, ref, two) == "conflict"
    assert writable.ref_target(gitdir, ref) == one
    assert writable._delete_ref(gitdir, ref, two) != "deleted" and writable.ref_target(gitdir, ref) == one


# ---------------------------------------------------------------- publication

class Crash(Exception):
    pass


def outcome(**kw):
    return writable.TurnOutcome(reply=kw.pop("reply", "Done: README extended."), usage={"input_tokens": 10},
                                session_id="s-1", **kw)


def proposals(bus, tid):
    return [m for m in bus.history(tid)["messages"] if m["kind"] == "change_proposal"]


def test_publish_commits_creates_the_ref_and_posts_once(ws_edit):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    pub = writable.publish(bus, job, tid, "codex", outcome(partial=True, partial_reason="timed out"), 10**9)
    assert pub["state"] == "posted" and pub["n"] == 1 and pub["ref"] == f"refs/agent-bus/{tid}/1"
    assert writable.ref_target(pub["gitdir"], pub["ref"]) == pub["commit_id"]
    [m] = proposals(bus, tid)
    assert m["sender"] == "system" and m["trust"] == "peer_data" and m["id"] == pub["message_id"]
    assert m["data"]["commit"] == pub["commit_id"] and m["data"]["partial"] is True
    assert m["data"]["usage_input_tokens"] == 10 and m["data"]["job_id"] == job
    assert all(not isinstance(v, (dict, list)) for v in m["data"].values())
    assert "[peer_data from codex" in m["body"] and "Done: README extended." in m["body"]
    again = writable.publish(bus, job, tid, "codex", outcome(reply="something else"), 10**9)
    assert again == pub and len(proposals(bus, tid)) == 1


@pytest.mark.parametrize("stage", ["inputs", "ref", "ref_written", "posted"])
def test_a_crash_at_each_publication_state_replays_without_moving_or_duplicating(ws_edit, monkeypatch, stage):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]

    def crash(at):
        if at == stage:
            raise Crash(at)
    monkeypatch.setattr(writable, "_checkpoint", crash)
    with pytest.raises(Crash):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    first = bus.publication(job)
    (c["ws"] / "README.md").write_text("edited after the crash: must not be captured again\n")
    monkeypatch.setattr(writable, "_checkpoint", lambda at: None)
    pub = writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert pub["state"] == "posted" and pub["n"] == 1 and pub["commit_id"] == first["commit_id"]
    assert writable.ref_target(pub["gitdir"], pub["ref"]) == first["commit_id"]
    assert len(proposals(bus, tid)) == 1 and len(bus.publications(tid)) == 1
    refs = git(c["repo"], "for-each-ref", "--format=%(refname)", "refs/agent-bus/")
    assert refs == f"refs/agent-bus/{tid}/1"


def test_a_crash_before_the_inputs_are_recorded_captures_again(ws_edit, monkeypatch):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    monkeypatch.setattr(writable, "diff_summary", lambda *a: (_ for _ in ()).throw(Crash("before inputs")))
    with pytest.raises(Crash):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert bus.publication(job)["state"] == "intent" and bus.publication(job)["commit_id"] is None
    monkeypatch.undo()
    pub = writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert pub["state"] == "posted" and pub["n"] == 1


def test_a_recorded_commit_collected_before_its_ref_is_captured_again(ws_edit, monkeypatch):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    monkeypatch.setattr(writable, "_checkpoint", lambda at: (_ for _ in ()).throw(Crash()) if at == "inputs" else 0)
    with pytest.raises(Crash):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    monkeypatch.setattr(writable, "_checkpoint", lambda at: None)
    real = writable.commit_exists
    seen: list = []

    def gone_once(g, cm):  # the recorded commit was collected (gc) before its ref was written
        if not seen:
            seen.append(cm)
            return False
        return real(g, cm)
    monkeypatch.setattr(writable, "commit_exists", gone_once)
    pub = writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert seen and pub["state"] == "posted" and len(proposals(bus, tid)) == 1


def test_the_next_job_publishes_n_plus_one_on_the_same_base(ws_edit):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    one = writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    end_jobs(bus, tid)
    (c["ws"] / "README.md").write_text("revised\n")
    job2, _ = bus.create_job(tid, "change", {"revise": 1}, None)
    two = writable.publish(bus, job2["id"], tid, "codex", outcome(), 10**9)
    assert two["n"] == 2 and two["ref"].endswith("/2") and two["base"] == one["base"]
    assert git(c["repo"], "log", "-1", "--format=%P", two["commit_id"]) == c["base"]
    assert len(proposals(bus, tid)) == 2


def test_a_conflicting_ref_parks_the_thread_and_is_never_moved(ws_edit):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    git(c["repo"], "update-ref", f"refs/agent-bus/{tid}/1", c["base"])
    with pytest.raises(BusError) as e:
        writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    assert e.value.code == "REF_CONFLICT"
    assert git(c["repo"], "rev-parse", f"refs/agent-bus/{tid}/1") == c["base"]
    assert bus.thread(tid)["status"] == "needs_human" and not proposals(bus, tid)
    assert "never moved" in bus.history(tid)["messages"][-1]["body"]


def test_a_refused_capture_is_recorded_and_not_retried(ws_edit):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    (c["ws"] / "out").symlink_to("/etc/passwd")
    with pytest.raises(writable.CaptureRefused):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    (c["ws"] / "out").unlink()
    with pytest.raises(BusError) as e:
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert e.value.code == "WORKSPACE_REFUSED" and "symlink out of the workspace" in e.value.message
    assert bus.publication(job)["state"] == "refused" and not proposals(bus, tid)


def test_a_replaced_workspace_is_never_captured(ws_edit):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    ws = c["ws"]
    os.rename(ws, ws.with_name("old"))
    ws.mkdir()
    with pytest.raises(BusError, match="workspace is replaced"):
        writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    assert bus.publication(bus.jobs(tid)[-1]["id"])["commit_id"] is None


# ---------------------------------------------------------------- prune

def test_prune_deletes_closed_threads_refs_but_not_one_an_open_review_uses(ws_edit, no_spawn):
    c = ws_edit
    bus, tid, repo = c["bus"], c["tid"], c["repo"]
    pub = writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    end_jobs(bus, tid)
    assert writable.prune(bus) == {"deleted_refs": [], "kept_refs": [], "skipped_refs": [],
                                   "removed_workspaces": []}  # still open
    review = Service(bus, HUMAN).request_review("claude", str(repo), c["base"], pub["commit_id"])["thread"]["id"]
    bus.transition(tid, "resolved")
    out = writable.prune(bus)
    assert out["kept_refs"] == [pub["ref"]] and out["removed_workspaces"] == [tid]
    assert writable.ref_target(pub["gitdir"], pub["ref"]) == pub["commit_id"]
    bus.cancel_thread(review)
    assert writable.prune(bus)["deleted_refs"] == [pub["ref"]]
    assert writable.ref_target(pub["gitdir"], pub["ref"]) is None
    assert bus.publication(pub["job_id"])["state"] == "posted"  # provenance stays
    # codex-6: once pruned, no review may pin that commit (checked where its refs are written)
    with pytest.raises(BusError) as e:
        Service(bus, HUMAN).request_review("claude", str(repo), c["base"], pub["commit_id"])
    assert e.value.code == "CHANGE_PRUNED"


def test_prune_leaves_a_symbolic_ref_and_a_moved_repository_alone(ws_edit, tmp_path):
    """codex-3 and codex-5 on #373."""
    c = ws_edit
    bus, tid, repo = c["bus"], c["tid"], c["repo"]
    pub = writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    git(repo, "branch", "victim", pub["commit_id"])
    git(repo, "update-ref", "-d", pub["ref"])
    git(repo, "symbolic-ref", pub["ref"], "refs/heads/victim")  # resolves to the recorded commit
    out = writable.prune(bus)
    assert out["deleted_refs"] == [] and "symbolic" in out["skipped_refs"][0]
    assert git(repo, "rev-parse", "refs/heads/victim") == pub["commit_id"]
    git(repo, "symbolic-ref", "-d", pub["ref"])
    git(repo, "update-ref", pub["ref"], pub["commit_id"])
    os.rename(repo, tmp_path / "moved")
    subprocess.run(["cp", "-a", str(tmp_path / "moved"), str(repo)], check=True)  # a copy, same ref and commit
    out = writable.prune(bus)
    assert out["deleted_refs"] == [] and "is replaced" in out["skipped_refs"][0]
    assert git(repo, "rev-parse", pub["ref"]) == pub["commit_id"]


def test_a_crash_between_marking_and_deleting_still_refuses_reviews_and_is_finished_later(ws_edit, no_spawn,
                                                                                        monkeypatch):
    """codex-6 on #373: prune's decision is durable before any ref is deleted."""
    c = ws_edit
    bus, tid, repo = c["bus"], c["tid"], c["repo"]
    pub = writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    monkeypatch.setattr(writable, "_delete_ref", lambda *a: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        writable.prune(bus)
    assert writable.ref_target(pub["gitdir"], pub["ref"]) == pub["commit_id"]  # not deleted yet ...
    with pytest.raises(BusError) as e:  # ... but no review may pin it now
        Service(bus, HUMAN).request_review("claude", str(repo), c["base"], pub["commit_id"])
    assert e.value.code == "CHANGE_PRUNED"
    monkeypatch.undo()
    assert writable.prune(bus)["deleted_refs"] == [pub["ref"]]


def test_an_imported_proposal_commit_stays_reviewable_after_prune(ws_edit, no_spawn):
    """codex-11 on #373: whether another ref holds the commit is asked when the review registers."""
    c = ws_edit
    bus, tid, repo = c["bus"], c["tid"], c["repo"]
    pub = writable.publish(bus, bus.jobs(tid)[-1]["id"], tid, "codex", outcome(), 10**9)
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    assert writable.prune(bus)["deleted_refs"] == [pub["ref"]]
    review = {"repo": os.path.realpath(repo), "head_commit_id": pub["commit_id"]}
    with pytest.raises(BusError, match="no other ref holds it"):
        bus._refuse_pruned(review)
    git(repo, "branch", "imported", pub["commit_id"])  # imported (or fetched) after the prune
    bus._refuse_pruned(review)
    assert Service(bus, HUMAN).request_review("claude", str(repo), c["base"], pub["commit_id"])["thread"]
    git(repo, "branch", "-D", "imported")
    with pytest.raises(BusError):
        bus._refuse_pruned(review)
    bus._refuse_pruned({**review, "repo": "/elsewhere"})  # another repo: never


def test_replay_of_an_unfinished_publication_stops_once_pruned(ws_edit, monkeypatch):
    """codex-12 on #373."""
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    monkeypatch.setattr(writable, "_checkpoint", lambda at: (_ for _ in ()).throw(Crash()) if at == "ref_written" else 0)
    with pytest.raises(Crash):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    monkeypatch.setattr(writable, "_checkpoint", lambda at: None)
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    pub = bus.publication(job)
    assert writable.prune(bus)["deleted_refs"] == [pub["ref"]]
    with pytest.raises(BusError) as e:
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert e.value.code == "CHANGE_PRUNED"
    assert writable.ref_target(pub["gitdir"], pub["ref"]) is None and not proposals(bus, tid)


def test_prune_never_interleaves_with_a_publication(ws_edit, monkeypatch):
    """codex-12 and codex-14 on #373: prune works on a thread only under its workspace lock, which a
    publication holds throughout, so it can't mark or delete a ref the publication is writing."""
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    seen = {}

    def prune_now(at):
        if at == "ref":
            end_jobs(bus, tid)
            bus.transition(tid, "resolved")
            seen["prune"] = writable.prune(bus)
    monkeypatch.setattr(writable, "_checkpoint", prune_now)
    pub = writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert pub["state"] == "posted" and not pub["pruned_at"]
    assert seen["prune"]["deleted_refs"] == [] and "in use" in seen["prune"]["skipped_refs"][0]
    monkeypatch.setattr(writable, "_checkpoint", lambda at: None)
    assert writable.prune(bus)["deleted_refs"] == [pub["ref"]]


def test_a_symbolic_ref_is_never_created_through_or_taken_as_the_proposal(ws_edit):
    c = ws_edit
    gitdir, ref = c["rec"]["gitdir"], f"refs/agent-bus/{c['tid']}/1"
    commit = writable.build_commit(gitdir, c["base"], str(c["ws"]), c["tid"], 1, "codex", 10**9)
    git(c["repo"], "symbolic-ref", ref, "refs/heads/unborn")
    assert writable.create_ref(gitdir, ref, commit) == "conflict"
    git(c["repo"], "branch", "atit", commit)
    git(c["repo"], "symbolic-ref", ref, "refs/heads/atit")  # resolves to the very commit
    assert writable.create_ref(gitdir, ref, commit) == "conflict"
    assert subprocess.run(["git", "-C", str(c["repo"]), "rev-parse", "--verify", "-q", "refs/heads/unborn"],
                          capture_output=True).returncode != 0


def test_a_posted_job_replays_after_its_thread_and_workspace_are_gone(ws_edit):
    """codex-7 on #373: the terminal states don't need the workspace."""
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    pub = writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    end_jobs(bus, tid)
    bus.transition(tid, "resolved")
    assert writable.remove_workspace(bus, tid) and bus.workspace(tid) is None
    assert writable.publish(bus, job, tid, "codex", outcome(), 10**9) == pub


def test_symlinks_count_toward_the_caps(ws_edit, monkeypatch):
    """codex-9 on #373."""
    c = ws_edit
    for i in range(5):
        (c["ws"] / f"l{i}").symlink_to("README.md")
    monkeypatch.setattr(writable, "MAX_FILES", 8)
    with pytest.raises(writable.CaptureRefused, match="files, over 8"):
        writable.build_commit(c["rec"]["gitdir"], c["base"], str(c["ws"]), c["tid"], 1, "codex", 10**9)


# ---------------------------------------------------------------- cgroup scopes

def test_quiesce_needs_an_empty_or_gone_scope_not_a_failed_kill(tmp_path, monkeypatch):
    """codex-8 on #373: a scope still populated whose cgroup.kill can't be written isn't quiet."""
    monkeypatch.setattr(writable, "CGROUP_ROOT", str(tmp_path))
    cg = tmp_path / "agent-bus-j-1.scope"
    cg.mkdir()
    (cg / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    assert writable.quiesce(str(cg), wait_s=0.2) is False
    (cg / "cgroup.events").unlink()
    assert writable.quiesce(str(cg), wait_s=0.2) is False  # no events file, but the scope is there
    (cg / "cgroup.events").write_text("populated 0\n")
    assert writable.quiesce(str(cg), wait_s=0.2) is True
    import shutil
    shutil.rmtree(cg)
    assert writable.quiesce(str(cg), wait_s=0.2) is True

def test_scope_names_and_targets_are_checked():
    with pytest.raises(ValueError):
        writable.scope_command("evil; rm -rf /", ["true"])
    with pytest.raises(ValueError):
        writable.quiesce("/sys/fs/cgroup/user.slice")
    if writable.systemd_run() is None:
        with pytest.raises(BusError):  # never a bare name the turn's PATH would resolve (codex-6 on #375)
            writable.scope_command("agent-bus-j-1", ["true"])
        return
    argv = writable.scope_command("agent-bus-j-1", ["true"])
    assert argv[0] == writable.systemd_run() and os.path.isabs(argv[0])
    assert argv[1:4] == ["--user", "--scope", "--quiet"]


def _scopes_work() -> bool:
    if writable.cgroup_problems():
        return False
    try:
        return subprocess.run(writable.scope_command(f"agent-bus-check-{os.getpid()}", ["true"]),
                              capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _scopes_work(), reason="no systemd user manager with cgroup v2 scopes here")
def test_a_detached_writer_stays_in_the_scope_until_cgroup_kill(tmp_path):
    """Step 0 of the slice, as a test: a setsid writer outlives its launcher but not its scope."""
    out = tmp_path / "out"
    unit = writable.scope_unit("jtest")
    proc = subprocess.Popen(writable.scope_command(unit, [
        "sh", "-c", f"setsid sh -c 'while :; do echo x >> {out}; sleep 0.05; done' </dev/null >/dev/null 2>&1 & "
                    "sleep 0.5"]))
    try:
        cg = writable.scope_dir(proc.pid, unit)
        assert cg and cg.endswith(f"/{unit}.scope")
        proc.wait(timeout=20)  # the launcher is gone ...
        assert writable.populated(cg) is True  # ... its detached writer is still in the scope
        before = out.stat().st_size
        time.sleep(0.3)
        assert out.stat().st_size > before
        assert writable.quiesce(cg)
        assert writable.populated(cg) in (False, None)
        after = out.stat().st_size
        time.sleep(0.3)
        assert out.stat().st_size == after
    finally:
        subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", f"{unit}.scope"], capture_output=True)


def test_a_replay_refuses_a_replaced_checkout_before_writing_the_ref(ws_edit, monkeypatch, tmp_path):
    c = ws_edit
    bus, tid = c["bus"], c["tid"]
    job = bus.jobs(tid)[-1]["id"]
    monkeypatch.setattr(writable, "_checkpoint", lambda at: (_ for _ in ()).throw(Crash()) if at == "inputs" else 0)
    with pytest.raises(Crash):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    monkeypatch.setattr(writable, "_checkpoint", lambda at: None)
    os.rename(c["repo"], tmp_path / "elsewhere")
    git(tmp_path, "init", "-q", str(c["repo"]))  # another repository at the same path
    with pytest.raises(BusError, match="the git directory .* is replaced"):
        writable.publish(bus, job, tid, "codex", outcome(), 10**9)
    assert bus.publication(job)["state"] == "intent"
    assert git(tmp_path / "elsewhere", "for-each-ref", "refs/agent-bus/") == ""
