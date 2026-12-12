"""Writable participants' substrate (#17 stage 2, docs/design/writable-participants.md).

A participant (Codex, at first) will write a change in a workspace of its own; when its turn ends,
agent-bus commits the workspace on the pinned base under a ref it owns,
``refs/agent-bus/<thread>/<n>``, and posts the ref on the thread.  This module is everything but
the turn itself, which a later change adds:

- ``check_root``: the launch-time sanity check that ``writable_root`` is storage of its own with a
  hard size bound (``WRITABLE_ROOT_UNBOUNDED`` otherwise);
- the workspace: made under that root, recorded with pinned identities (device and inode of the
  workspace, the checkout and its git common directory, never followed through a link), spared by
  ``snapshot.sweep`` while its thread is open, removed once the thread is closed or gone;
- the committer: validates the tree without following a link, stages the bytes through no-follow
  descriptors, and makes the commit with git plumbing in the user's repository from a scratch
  directory, running nothing from the workspace (no hooks, fsmonitor, filters or textconv), under a
  create-only ref;
- ``publish``: the crash-safe publication keyed by the job (``change_publications``), so a
  replayed job never moves a ref, allocates n + 1 or posts twice;
- the cgroup v2 scope helpers for quiescence: ``cgroup.kill``, then ``populated 0``.

Host assumptions (no Nix at runtime): Linux, cgroup v2 at /sys/fs/cgroup with a systemd user
manager that can start transient scopes (``systemd-run --user --scope``), and ``git`` on
agent-bus's own PATH.  The bounded storage is the operator's to provision (see check_root).
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from . import config as cfg
from . import snapshot
from .db import SYSTEM, Bus, BusError, wrap_peer

UNBOUNDED = "WRITABLE_ROOT_UNBOUNDED"
REF_PREFIX = "refs/agent-bus/"
ZERO = "0" * 40
SHA1 = re.compile(r"[0-9a-f]{40}")
PARTICIPANT = re.compile(r"[a-z][a-z0-9-]{0,31}")

# Commit caps (first slice): past one, the change is refused with the reason.
MAX_FILES = 20_000
MAX_FILE_BYTES = 10 * 1024 * 1024
# What a change_proposal carries of the participant's reply and of the diff (head and tail).
MAX_REPLY_CHARS = 20_000
MAX_DIFF_EXCERPT = 32 * 1024
GIT_TIMEOUT_S = 300
LOCK_WAIT_S = 60

MOUNTINFO = "/proc/self/mountinfo"
# Filesystems that can be storage of their own when mounted at the root: a tmpfs (with size=),
# or a dedicated partition, logical volume or fully preallocated loop image.  Not overlay, fuse,
# network filesystems or anything else that draws on another filesystem's space.
BLOCK_FS = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs"})


class CaptureRefused(BusError):
    """The workspace can't be committed; ``problems`` names every reason."""

    def __init__(self, code: str, problems: list[str]):
        self.problems = problems
        super().__init__(code, "the workspace can't be committed: " + "; ".join(problems))


# ---------------------------------------------------------------- the bounded root

@dataclass
class Mount:
    majmin: str
    root: str          # the mounted filesystem's directory shown here ("/": all of it)
    point: str
    fstype: str
    source: str
    super_opts: list[str] = field(default_factory=list)


def _unescape(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def mounts(path: str = "") -> list[Mount]:
    """/proc/self/mountinfo, in order (a later mount at a point is on top of earlier ones)."""
    out = []
    with open(path or MOUNTINFO) as f:
        for line in f:
            pre, _, post = line.rstrip("\n").partition(" - ")
            a, b = pre.split(" "), post.split(" ")
            if len(a) < 5 or len(b) < 3:
                continue
            out.append(Mount(a[2], _unescape(a[3]), _unescape(a[4]), b[0], _unescape(b[1]), b[2].split(",")))
    return out


def _statvfs_total(path: str) -> int:
    v = os.statvfs(path)
    return v.f_blocks * v.f_frsize


def _loop_backing(source: str) -> str | None:
    """The backing file of a loop device (/dev/loopN), or None if it isn't one."""
    m = re.fullmatch(r"/dev/(loop\d+)", source)
    if not m:
        return None
    return Path(f"/sys/block/{m.group(1)}/loop/backing_file").read_text().strip()


def _sparse(path: str) -> bool:
    """Whether a file has a hole (SEEK_HOLE before its end): a sparse loop image still draws on
    the free blocks of the filesystem it is on."""
    fd = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        return size > 0 and os.lseek(fd, 0, os.SEEK_HOLE) < size
    finally:
        os.close(fd)


def _dev(path: str) -> int:
    return os.stat(path).st_dev


def _existing(path: str) -> str:
    """``path``, or its nearest existing ancestor."""
    p = os.path.abspath(path)
    while not os.path.exists(p) and p != os.path.dirname(p):
        p = os.path.dirname(p)
    return p


def _within(path: str, top: str) -> bool:
    return path == top or path.startswith(top.rstrip(os.sep) + os.sep)


def _own_dirs() -> list[str]:
    """agent-bus's own state, snapshots, writable copies and read slots."""
    state = os.path.realpath(_existing(str(cfg.state_dir())))
    return [os.path.realpath(cfg.state_dir()), state, os.path.realpath(snapshot.work_root().parent),
            os.path.realpath(snapshot.slot_root())]


def check_root(conf: cfg.Config, checkout: str | None = None) -> str:
    """The writable root's real path, if it passes the launch check; else BusError
    WRITABLE_ROOT_UNBOUNDED naming every problem.  A sanity check, not proof: bounded storage is
    the operator's precondition (docs/design/writable-participants.md, "Bounded storage").

    The root is a mount point, of a whole filesystem (not a bind mount of a directory in another)
    that is mounted nowhere else; its device differs from the state directory's, HOME's, /tmp's
    and the checkout's; it is a tmpfs mounted with ``size=``, or a block filesystem (ext2-4, xfs,
    btrfs, f2fs) whose loop image, if it is on one, has no holes; and its total size is at most
    ``writable_root_bytes``.  A directory under a project quota or btrfs qgroup isn't accepted:
    statfs may show a quota's soft limit, and its hard limit can't be read without privileges
    (codex-4 on #373)."""
    root, limit = conf.writable_root, conf.writable_root_bytes
    if not root:
        raise BusError(UNBOUNDED, "writable_root isn't set: writable turns need storage of its own with a hard "
                                  "size bound (see docs/design/writable-participants.md)")
    problems: list[str] = []
    real = os.path.realpath(root)
    try:
        st = os.lstat(root)
    except OSError as e:
        raise BusError(UNBOUNDED, f"writable_root {root}: {e.strerror}") from None
    if stat.S_ISLNK(st.st_mode) or real != os.path.normpath(root):
        problems.append("it is reached through a symlink: name its real path")
    elif not stat.S_ISDIR(st.st_mode):
        problems.append("it isn't a directory")
    for own in _own_dirs():
        if _within(real, own) or _within(own, real):
            problems.append(f"it overlaps agent-bus's own directory {own}")
            break
    if not problems:
        try:
            all_mounts = mounts()
        except OSError as e:
            all_mounts = []
            problems.append(f"{MOUNTINFO} can't be read: {e.strerror}")
        if all_mounts:
            problems += _mount_problems(real, limit, all_mounts, checkout)
    if problems:
        raise BusError(UNBOUNDED, f"writable_root {root} isn't bounded storage of its own: " + "; ".join(problems))
    return real


def _mount_problems(real: str, limit: int, all_mounts: list[Mount], checkout: str | None) -> list[str]:
    here = [m for m in all_mounts if m.point == real]
    if not here:
        return ["it isn't a mount point (by /proc/self/mountinfo): mount a tmpfs with size= or a dedicated "
                "filesystem there"]
    m = here[-1]
    problems = []
    if m.root != "/":
        problems.append(f"it is a bind mount of {m.root} in another filesystem, not a filesystem of its own")
    elsewhere = sorted({o.point for o in all_mounts if o.majmin == m.majmin and o.point != real})
    if elsewhere:
        problems.append(f"its filesystem is also mounted at {', '.join(elsewhere)}")
    if m.fstype == "tmpfs":
        if not any(o.startswith("size=") for o in m.super_opts):
            problems.append("it is a tmpfs without size= (half the memory by default)")
    elif m.fstype in BLOCK_FS:
        try:
            backing = _loop_backing(m.source)
            if backing is not None and _sparse(backing):
                problems.append(f"it is on a sparse loop image ({backing}), which draws on another filesystem")
        except OSError as e:
            problems.append(f"its loop device's backing file can't be checked: {e.strerror}")
    else:
        problems.append(f"filesystem type {m.fstype} doesn't qualify (tmpfs with size=, or a dedicated "
                        f"{'/'.join(sorted(BLOCK_FS))} filesystem)")
    try:
        dev = _dev(real)
        others = {"the state directory": str(cfg.state_dir()), "HOME": os.path.expanduser("~"), "/tmp": "/tmp"}
        if checkout:
            others["the checkout"] = checkout
        for name, p in others.items():
            if _dev(_existing(p)) == dev:
                problems.append(f"it is on the same device as {name}")
        total = _statvfs_total(real)
    except OSError as e:
        return problems + [f"it can't be checked: {e.strerror}"]
    if total <= 0:
        problems.append("its filesystem reports no size")
    elif total > limit:
        problems.append(f"its size ({total} bytes) is over writable_root_bytes ({limit})")
    return problems


# ---------------------------------------------------------------- cgroup v2 scopes (quiescence)

CGROUP_ROOT = "/sys/fs/cgroup"
UNIT = re.compile(r"agent-bus-[0-9A-Za-z_-]{1,80}")


def cgroup_problems() -> list[str]:
    """Why a per-turn scope can't be used here (empty: it can).  Writable turns are refused
    without one (fail closed)."""
    problems = []
    try:
        if not any(m.point == CGROUP_ROOT and m.fstype == "cgroup2" for m in mounts()):
            problems.append(f"{CGROUP_ROOT} isn't a cgroup v2 mount")
    except OSError as e:
        problems.append(f"{MOUNTINFO} can't be read: {e.strerror}")
    own = cgroup_of(os.getpid())
    if own and not os.path.exists(os.path.join(own, "cgroup.kill")):
        problems.append("this kernel's cgroups have no cgroup.kill (Linux 5.14 or later is needed)")
    if not systemd_run():
        problems.append("systemd-run isn't on PATH")
    if not _unshare():
        problems.append("unshare (util-linux) isn't on PATH: a turn runs in a cgroup namespace of its own")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime or not os.path.exists(os.path.join(runtime, "systemd", "private")) \
            and not os.path.exists(os.path.join(runtime, "bus")):
        problems.append("no systemd user manager is reachable (XDG_RUNTIME_DIR)")
    return problems


def scope_unit(job_id: str) -> str:
    name = f"agent-bus-{job_id}-{uuid.uuid4().hex[:8]}"
    if not UNIT.fullmatch(name):
        raise ValueError(f"bad scope name {name!r}")
    return name


def scope_command(unit: str, argv: list[str]) -> list[str]:
    """``argv`` run in a transient systemd user scope of its own, ``<unit>.scope``: systemd-run
    registers the scope with its own pid, then execs ``argv``, so every descendant (whatever it
    does with sessions or process groups) is in that cgroup."""
    if not UNIT.fullmatch(unit):
        raise ValueError(f"bad scope name {unit!r}")
    launcher = systemd_run()
    if not launcher:
        raise BusError("CGROUP_UNAVAILABLE", "systemd-run isn't on agent-bus's PATH")
    return [launcher, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--", *argv]


def _absolute(name: str) -> str | None:
    """``name`` as found on agent-bus's own PATH, by its real path: what a writable turn is launched
    with and what the launch gate fingerprints are the same file, whatever PATH the participant's
    turn gets (codex-6 on #375)."""
    found = shutil.which(name)
    return os.path.realpath(found) if found and os.path.isabs(found) else None


def systemd_run() -> str | None:
    return _absolute("systemd-run")


def _unshare() -> str | None:
    return _absolute("unshare")


# The launch fence (codex-2 on #375): the contained command execs the CLI only once the worker,
# having seen it in its scope and cgroup namespace, writes "go" on the pipe at fd argv[1].  A
# launcher whose worker died before that reads EOF (the kernel closes the write end) and exits,
# so a scope that appears after recovery gave up on it can hold nothing that writes.
FENCE = (
    "import os, sys\n"
    "fd = int(sys.argv[1])\n"
    "got = b''\n"
    "while len(got) < 3:\n"
    "    part = os.read(fd, 3 - len(got))\n"
    "    if not part:\n"
    "        break\n"
    "    got += part\n"
    "os.close(fd)\n"
    "if got != b'go\\n':\n"
    "    sys.exit(97)\n"
    "os.execv(sys.argv[2], sys.argv[2:]) if os.path.isabs(sys.argv[2]) else os.execvp(sys.argv[2], sys.argv[2:])\n"
)


def fence_command(fd: int, argv: list[str]) -> list[str]:
    """``argv`` behind the launch fence (FENCE), reading "go" from inherited fd ``fd``."""
    return [os.path.realpath(sys.executable), "-I", "-S", "-c", FENCE, str(fd), *argv]


def contained_command(unit: str, argv: list[str], fence_fd: int | None = None) -> list[str]:
    """``argv`` as a writable turn launches it (PR 2, docs/design/writable-participants.md
    "Containment"): in a transient scope of its own (``scope_command``), and there in a cgroup
    namespace rooted at that scope (``unshare --user --map-current-user --cgroup``: no mount or
    pid namespace, so the CLI's own sandbox nests as it runs unwrapped).  Step 0 found that a
    same-user process outside a cgroup namespace can move itself into a sibling scope; inside
    one, with nsdelegate, the move is refused, so nothing the turn starts can leave the scope
    that ``quiesce`` empties.  The uid inside stays the user's, and an exec drops the namespace's
    capabilities (a non-root uid)."""
    unshare = _unshare()
    if not unshare:
        raise BusError("CGROUP_UNAVAILABLE", "unshare (util-linux) isn't on agent-bus's PATH")
    if fence_fd is not None:
        argv = fence_command(fence_fd, argv)
    return scope_command(unit, [unshare, "--user", "--map-current-user", "--cgroup", "--", *argv])


def _cgroup_ns(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/ns/cgroup")
    except OSError:
        return None


def contained(pid: int, unit: str, wait_s: float = 10.0) -> str | None:
    """The scope's cgroup once ``pid`` (started with contained_command) is in it and in a cgroup
    namespace of its own (systemd-run has exec'd unshare, and unshare has unshared); None if that
    never happened in time (the caller ends the process group and the turn: fail closed)."""
    cgdir = scope_dir(pid, unit, wait_s)
    if cgdir is None:
        return None
    own = _cgroup_ns(os.getpid())
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        ns = _cgroup_ns(pid)
        if ns is None or cgroup_of(pid) != cgdir:
            return None
        if ns != own:
            return cgdir
        time.sleep(0.01)
    return None


def cgroup_of(pid: int) -> str | None:
    """The cgroup v2 directory of a process, or None."""
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return CGROUP_ROOT + line[3:]
    except OSError:
        return None
    return None


def scope_dir(pid: int, unit: str, wait_s: float = 10.0) -> str | None:
    """The scope's cgroup once ``pid`` (started with scope_command) is in it, or None if it
    never got there (systemd-run failed, or the process ended first)."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        d = cgroup_of(pid)
        if d is None:
            return None
        if d.endswith(f"/{unit}.scope"):
            return d
        time.sleep(0.02)
    return None


def populated(cgdir: str) -> bool | None:
    """``cgroup.events``' populated flag; None if it can't be found (quiesce then counts the scope
    empty only once its directory is gone: a cgroup can only be removed when empty)."""
    try:
        for line in Path(cgdir, "cgroup.events").read_text().splitlines():
            if line.startswith("populated "):
                return line.split()[1] != "0"
    except FileNotFoundError:
        return None
    return True  # unreadable or malformed: count it as still running (fail closed)


def quiesce(cgdir: str, wait_s: float = 10.0) -> bool:
    """Kill every process in the scope (``cgroup.kill``) and wait until it says ``populated 0``,
    or is gone (systemd removes an empty transient scope).  The only condition for capture; False
    if it didn't empty in time (the caller parks the thread and captures nothing)."""
    if not _within(os.path.realpath(cgdir), CGROUP_ROOT) or not UNIT.fullmatch(Path(cgdir).name.removesuffix(".scope")):
        raise ValueError(f"not an agent-bus scope: {cgdir}")
    deadline = time.monotonic() + wait_s
    while True:
        state = populated(cgdir)
        if state is False or (state is None and not os.path.lexists(cgdir)):
            return True  # seen empty, or the scope directory itself is gone
        try:
            with open(os.path.join(cgdir, "cgroup.kill"), "w") as f:
                f.write("1")
        except OSError:
            pass  # judged again by what cgroup.events and the directory say, never by this
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def scope_cgroup(unit: str) -> tuple[bool, str | None]:
    """(known, cgroup directory) of a recorded scope from the user manager: (True, None) when no
    such unit is loaded (it ended: an empty transient scope is collected), (False, None) when that
    can't be told (the caller then counts it as still running: fail closed)."""
    if not UNIT.fullmatch(unit):
        return False, None
    ctl = _absolute("systemctl")
    if not ctl:
        return False, None
    try:
        out = subprocess.run([ctl, "--user", "show", "--property=ControlGroup", "--value", "--", f"{unit}.scope"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False, None
    if out.returncode != 0:
        return False, None
    cg = out.stdout.strip()
    return True, (CGROUP_ROOT + cg if cg.startswith("/") else None)


def settle_scopes(bus: Bus, thread_id: str, wait_s: float = 30.0) -> list[str]:
    """Empty every scope recorded for the thread's writable turns (``Bus.add_scope``, before each
    launch) and forget those seen empty.  One never seen, and not loaded now, is forgotten: its
    launcher either never made it, or is behind the launch fence (FENCE), which its dead worker
    never opened, so nothing in it ever runs the CLI.  Returns the ones still running, or that can't be told
    apart from running: while any is left, the workspace may still be written to, so it is neither
    reused, captured nor removed (codex-2 on #375).  A worker that died mid-turn, or a scope that
    wouldn't empty, leaves its record for this."""
    left: list[str] = []
    for row in bus.scopes(thread_id):
        cg = row["cgroup"]
        if cg is None:
            known, cg = scope_cgroup(row["unit"])
            if not known:
                left.append(f"{row['unit']}: its state can't be read")
                continue
        try:
            quiet = cg is None or quiesce(cg, wait_s)
        except ValueError:
            quiet = False
        if quiet:
            bus.forget_scope(row["unit"])
        else:
            left.append(cg or row["unit"])
    return left


# ---------------------------------------------------------------- pinned identities

def pin(path: str) -> tuple[int, int] | None:
    """(device, inode) of the directory at ``path`` (absolute, real), reached one component at a
    time without following a link; None if it is missing there, or isn't a directory reached that
    way (a symlink or a file anywhere on the way)."""
    if not os.path.isabs(path):
        return None
    fd = os.open("/", _O_PATH | os.O_DIRECTORY)
    try:
        for part in [p for p in path.split("/") if p]:
            try:
                nxt = os.open(part, _O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                return None
            os.close(fd)
            fd = nxt
        st = os.fstat(fd)
        return st.st_dev, st.st_ino
    finally:
        os.close(fd)


def pin_state(path: str, dev: int, ino: int) -> str:
    """"present" (the pinned directory is still there), "gone" (nothing at the path, its parent
    still a directory reached without a link) or "replaced" (anything else)."""
    now = pin(path)
    if now == (dev, ino):
        return "present"
    if now is None and not os.path.lexists(path) and pin(os.path.dirname(path)) is not None:
        return "gone"
    return "replaced"


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The committer's environment: the worker's without any GIT_* variable (which could point
    git at another repository, index, object store or config), no lazy fetch or replacements."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
                "GIT_NO_REPLACE_OBJECTS": "1", "GIT_CONFIG_NOSYSTEM": "1"})
    env.update(extra or {})
    return env


def trusted_git() -> str:
    """git from agent-bus's own PATH, by absolute path (never one in a workspace)."""
    git = shutil.which("git")
    if not git or not os.path.isabs(git):
        raise BusError("BAD_REQUEST", "git isn't on agent-bus's PATH")
    return os.path.realpath(git)


def repo_identity(repo: str) -> dict:
    """The checkout and its git common directory, real paths and pinned identities.  The repo
    must be git or colocated jj (a non-colocated jj repo's git store is under .jj, where jj
    wouldn't see an agent-bus ref either), with SHA-1 object ids."""
    real = os.path.realpath(repo)
    env = _git_env()

    def rev_parse(*args: str) -> str:
        try:
            out = subprocess.run([trusted_git(), "rev-parse", *args], cwd=real, env=env, capture_output=True,
                                 text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return out.stdout.strip() if out.returncode == 0 else ""

    top = rev_parse("--show-toplevel")
    if not top or os.path.realpath(top) != real:
        kind = cfg.vcs(real)
        what = "a jj repo without a colocated git repo" if kind == "jj" else "not the root of a git checkout"
        raise BusError("UNSUPPORTED_VCS", f"{real} is {what}: changes need git or colocated jj")
    gitdir = os.path.realpath(rev_parse("--path-format=absolute", "--git-common-dir"))
    if rev_parse("--show-object-format") != "sha1":
        raise BusError("UNSUPPORTED_VCS", f"{real} doesn't use SHA-1 object ids")
    rp, gp = pin(real), pin(gitdir)
    if rp is None or gp is None:
        raise BusError("BAD_REQUEST", f"{real} or its git directory can't be reached without a symlink")
    return {"repo": real, "repo_dev": rp[0], "repo_ino": rp[1], "gitdir": gitdir, "gitdir_dev": gp[0],
            "gitdir_ino": gp[1]}


def git_common_dir(path: str) -> tuple[str, int, int] | None:
    """The git common directory of whatever ``path`` is in (a checkout, a linked worktree, the git
    directory itself): (real path, device, inode), or None when git doesn't find one.  How a
    review's repo is matched to a publication's pinned git directory (codex-1 on #376): every path
    into one repository gives the same answer."""
    try:
        out = subprocess.run([trusted_git(), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             cwd=os.path.realpath(path), env=_git_env(), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    gitdir = os.path.realpath(out.stdout.strip())
    try:
        st = os.stat(gitdir)
    except OSError:
        return None
    return gitdir, st.st_dev, st.st_ino


# ---------------------------------------------------------------- workspaces

def parent_dir(real_root: str) -> Path:
    """Per bus database, like snapshot.root(): another database's sweep never sees these."""
    return Path(real_root) / snapshot.root().name


def _ws_lock_path(thread_id: str) -> Path:
    locks = snapshot.root() / ".locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    return locks / f"{thread_id}.ws"


@contextmanager
def ws_lock(thread_id: str, wait: float = LOCK_WAIT_S) -> Iterator[bool]:
    """The thread's workspace lock: making a workspace, running a turn in it, committing it and
    removing it never interleave.  Yields whether it was taken within ``wait`` seconds."""
    if not snapshot._ID.fullmatch(thread_id):
        yield False
        return
    fd = os.open(_ws_lock_path(thread_id), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.1)
        yield True
    finally:
        os.close(fd)


# O_PATH is Linux-only; writable participants are too (cgroup scopes, mountinfo), but the module
# is imported everywhere, so it must import on macOS: a plain read-only open stands in there.
_O_PATH = getattr(os, "O_PATH", os.O_RDONLY)
_DIR = _O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_dir(path: str) -> int:
    """An O_PATH descriptor of the directory at ``path`` (absolute), reached one component at a
    time without following a link (OSError otherwise)."""
    fd = os.open("/", _O_PATH | os.O_DIRECTORY)
    try:
        for part in [p for p in path.split("/") if p]:
            nxt = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _subdir(parent: int, name: str) -> int:
    """``name`` in ``parent``, made 0700 if missing, opened without following a link: a symlink
    or file there is an OSError, never followed (codex-2 on #373)."""
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, _DIR, dir_fd=parent)


def _remove_entry(parent: int, name: str) -> None:
    """Remove ``name`` in ``parent`` without following it: a link or file is unlinked, a directory
    removed with everything in it (shutil.rmtree by descriptor, which never follows a link).
    Raises OSError if it can't."""
    try:
        st = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        snapshot._unlock(parent, name)
        shutil.rmtree(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def make_workspace(bus: Bus, conf: cfg.Config, thread_id: str, repo: str, base: str,
                   snap: snapshot.Snapshot, content: str | None = None, locked: bool = False) -> dict:
    """Make and record the change thread's workspace, ``<writable_root>/<bus>/<thread>/ws``: a
    plain-file, owner-only copy of the base's full snapshot (no .git or .jj), pinned by device and
    inode with the checkout and its git directory.  Refused unless the root passes check_root and
    the snapshot represents the base completely (a symlink out of the tree or a submodule left out
    would read as deleted in the commit).

    Ownership is the record's (codex-1, codex-10 on #373): the workspace is recorded before
    anything is made, then its thread directory is made by agent-bus alone (an existing one, or a
    link, is refused and never touched) and pinned; everything in that directory is the thread's.
    Every directory on the way is opened without following a link, and the copy goes through the
    thread directory's descriptor.

    ``content``: the commit whose tree the workspace holds, when not the base's (PR 2: a workspace
    gone or discarded between turns is rebuilt from the thread's last published proposal, still on
    its base).  ``locked``: the caller already holds the thread's workspace lock (a change job)."""
    if not snapshot._ID.fullmatch(thread_id):
        raise BusError("BAD_REQUEST", f"bad thread id {thread_id!r}")
    if not SHA1.fullmatch(base) or (content is not None and not SHA1.fullmatch(content)):
        raise BusError("BAD_REQUEST", "the base must be a full SHA-1 commit id")
    if not snap.path or snap.mode != "full" or snap.skipped or snap.head != (content or base):
        why = snap.reason or (f"{snap.skipped} entries (symlinks out of the tree, submodules) can't be copied"
                              if snap.skipped else "it isn't a full copy of the commit")
        raise BusError("SNAPSHOT_INCOMPLETE", f"the base's snapshot can't make a workspace: {why}")
    real_root = check_root(conf, checkout=repo)
    ident = repo_identity(repo)
    # A fresh name, recorded before the directory is made (codex-13): a directory at it can only
    # be the one this record made, even if a crash came before its pin was saved.
    tname = f"{thread_id}-{uuid.uuid4().hex}"
    tdir_path = os.path.join(real_root, snapshot.root().name, tname)
    path = os.path.join(tdir_path, "ws")
    with (_held() if locked else ws_lock(thread_id)) as mine:
        if not mine:
            raise BusError("THREAD_BUSY", f"{thread_id}'s workspace is in use")
        if bus.workspace(thread_id):
            raise BusError("BAD_REQUEST", f"{thread_id} already has a workspace")
        fds: list[int] = []
        made = False
        try:
            fds.append(_open_dir(real_root))
            fds.append(_subdir(fds[-1], snapshot.root().name))
            top = fds[-1]
            bus.record_workspace({"thread_id": thread_id, "tdir": tdir_path, "path": path, "base": base, **ident})
            os.mkdir(tname, 0o700, dir_fd=top)  # exclusive: anything already there is refused, untouched
            made = True
            fds.append(os.open(tname, _DIR, dir_fd=top))
            tdir = fds[-1]
            st = os.fstat(tdir)
            bus.pin_workspace(thread_id, tdir_dev=st.st_dev, tdir_ino=st.st_ino)
            snapshot.copy_writable(snap.path, f"/proc/self/fd/{tdir}/ws")
            w = os.open("ws", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=tdir)
            try:
                os.fchmod(w, 0o700)
                st = os.fstat(w)
            finally:
                os.close(w)
            if pin(path) != (st.st_dev, st.st_ino):
                raise OSError(errno.ELOOP, "the workspace can't be reached by its path without a symlink")
            bus.pin_workspace(thread_id, dev=st.st_dev, ino=st.st_ino)
        except OSError as e:
            rec = bus.workspace(thread_id)
            if rec and rec["tdir"] == tdir_path:
                if made:
                    _remove_locked(bus, thread_id)
                else:  # nothing was made (mkdir refused, codex-13): drop the reservation, touch nothing
                    bus.forget_workspace(thread_id, None, None)
            raise BusError("BAD_REQUEST", f"the workspace could not be made under {real_root}: {e}") from None
        finally:
            for fd in fds:
                os.close(fd)
    return bus.workspace(thread_id)


def _gone_with_parents(path: str) -> bool:
    """Whether nothing is at ``path`` and its nearest existing ancestor is a directory reached
    without a link: gone with some of its parents, never replaced through a symlink."""
    p = path
    while not os.path.lexists(p):
        if p == os.path.dirname(p):
            return False
        p = os.path.dirname(p)
    return p != path and pin(p) is not None


def verify_workspace(rec: dict) -> None:
    """Refuse a workspace whose pinned workspace, checkout or git directory is gone or replaced
    (BAD_REQUEST, or WORKSPACE_GONE when only the workspace is missing or was never finished).
    Nothing is followed."""
    ws = "gone" if rec["dev"] is None else pin_state(rec["path"], rec["dev"], rec["ino"])
    if ws == "replaced" and _gone_with_parents(rec["path"]):
        ws = "gone"  # its thread directory went too (a sweep, a tmpfs emptied by a reboot)
    states = {"workspace": ws,
              "checkout": pin_state(rec["repo"], rec["repo_dev"], rec["repo_ino"]),
              "git directory": pin_state(rec["gitdir"], rec["gitdir_dev"], rec["gitdir_ino"])}
    bad = {k: v for k, v in states.items() if v != "present"}
    if not bad:
        return
    if set(bad) == {"workspace"} and bad["workspace"] == "gone":
        raise BusError("WORKSPACE_GONE", f"{rec['thread_id']}'s workspace is gone")
    raise BusError("BAD_REQUEST", f"{rec['thread_id']}: " + ", ".join(f"the {k} is {v}" for k, v in bad.items()))


def _blob_id(data: bytes) -> str:
    import hashlib
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def codex_config_changes(rec: dict) -> list[str]:
    """What the participant added, changed or removed under ``.codex/`` in its workspace, relative
    to the base (docs/design/writable-participants.md: checked before every run of the CLI in it,
    before Codex reads any project config there).  Each entry as git sees it (mode and blob), read
    without following a link; any link there (``.codex`` itself or in it) is refused, whatever
    the base has, and anything that can't be read counts as a change (fail closed)."""
    top = os.path.join(rec["path"], ".codex")
    with tempfile.TemporaryDirectory(prefix="agent-bus-ref-") as scratch:
        out = _git(rec["gitdir"], ["ls-tree", "-r", "-z", rec["base"], "--", ".codex"], scratch, _git_env()).stdout
    base: dict[str, tuple[str, str]] = {}
    for item in [x for x in out.split(b"\0") if x]:
        meta, _, path = item.partition(b"\t")
        mode, _, sha = meta.decode().split(" ")
        base[os.fsdecode(path)] = (mode, sha)
    now: dict[str, tuple[str, str]] = {}
    problems: list[str] = []
    try:
        st = os.lstat(top)
    except FileNotFoundError:
        st = None
    except OSError:
        return [".codex: unreadable"]
    if st is not None and not stat.S_ISDIR(st.st_mode):
        problems.append(".codex: a link (Codex would read where it leads)" if stat.S_ISLNK(st.st_mode)
                        else ".codex: not a directory")
    elif st is not None:
        def unreadable(e: OSError) -> None:
            problems.append(f"{os.path.relpath(e.filename or top, rec['path'])}: unreadable")
        for root, dirs, names in os.walk(top, followlinks=False, onerror=unreadable):
            for name in dirs + names:
                path = os.path.join(root, name)
                rel = os.path.relpath(path, rec["path"])
                try:
                    lst = os.lstat(path)
                    if stat.S_ISLNK(lst.st_mode):
                        # Its target may be anywhere in the workspace, which the turn writes: never
                        # trusted, even one the base has (codex-7 on #375).
                        problems.append(f"{rel}: a link (Codex would read where it leads)")
                        now[rel] = ("link", "")
                    elif stat.S_ISREG(lst.st_mode):
                        data = _read_nofollow(rec["path"], rel)
                        if data is None:
                            problems.append(f"{rel}: unreadable")
                            continue
                        now[rel] = ("100755" if lst.st_mode & 0o100 else "100644", _blob_id(data))
                    elif not stat.S_ISDIR(lst.st_mode):
                        problems.append(f"{rel}: special file")
                except OSError:
                    problems.append(f"{rel}: unreadable")
    for rel in sorted(set(base) | set(now)):
        if now.get(rel, ("",))[0] == "link":
            continue  # already reported
        if rel not in now:
            problems.append(f"{rel}: removed")
        elif rel not in base:
            problems.append(f"{rel}: added")
        elif base[rel] != now[rel]:
            problems.append(f"{rel}: changed")
    return problems


def _verify_gitdir(pub: dict) -> None:
    """Before a ref is written or deleted: the git directory is still the one pinned when the
    publication began (codex-5 on #373), whatever became of the workspace."""
    state = pin_state(pub["gitdir"], pub["gitdir_dev"], pub["gitdir_ino"])
    if state != "present":
        raise BusError("BAD_REQUEST", f"{pub['thread_id']}: the git directory {pub['gitdir']} is {state}")


def _thread_open(bus: Bus, thread_id: str) -> bool:
    try:
        return bus.thread(thread_id)["status"] in ("open", "needs_human")
    except BusError:
        return False


def _remove_locked(bus: Bus, thread_id: str) -> bool:
    """remove_workspace's work, with the workspace lock held.  Only once every scope recorded for
    the thread is seen empty (settle_scopes), and after any publication a dead worker left
    unfinished has been finished from the workspace (recover_publications, codex-3 on #375)."""
    rec = bus.workspace(thread_id)
    if not rec:
        return True
    if settle_scopes(bus, thread_id):
        return False
    try:
        max_total = cfg.Config.load().max_snapshot_bytes
    except Exception:  # noqa: BLE001 - an unreadable config: kept for the next sweep
        return False
    if recover_publications(bus, thread_id, max_total):
        return False  # its only copy of an unpublished turn's work: kept for the next try
    try:
        parent = _open_dir(os.path.dirname(rec["tdir"]))
    except FileNotFoundError:
        parent = None  # the whole bus directory is gone: so is the thread directory
    except OSError:
        return False
    try:
        if parent is not None:
            name = os.path.basename(rec["tdir"])
            try:
                st = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None and rec["tdir_dev"] is None:
                # Never pinned: a crash between the mkdir and saving the pin, or a mkdir that never
                # happened.  Nothing goes into the directory before its pin is saved, so the one this
                # record made is empty: rmdir, which can't remove anything else (codex-13).  A
                # non-empty directory isn't provably ours, and is left alone.
                if stat.S_ISDIR(st.st_mode):
                    try:
                        os.rmdir(name, dir_fd=parent)
                    except OSError as e:
                        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                            return False
            elif st is not None:
                if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (rec["tdir_dev"], rec["tdir_ino"]):
                    return False  # replaced: never touched, the record kept
                _remove_entry(parent, name)
    except OSError:
        return False  # left as it is, record and all, for the next sweep or the human
    finally:
        if parent is not None:
            os.close(parent)
    return bus.forget_workspace(thread_id, rec["tdir_dev"], rec["tdir_ino"])


def remove_workspace(bus: Bus, thread_id: str, wait: float = LOCK_WAIT_S) -> bool:
    """Remove the thread's workspace: its pinned thread directory, everything in it, by descriptor,
    then its record.  Returns whether the record is gone.  Never follows anything, and keeps the
    record when the thread directory was replaced or couldn't be removed (codex-1 on #373); a
    thread directory that is gone just loses its record.  False too while the lock is held (a turn
    or commit runs in it)."""
    with ws_lock(thread_id, wait=wait) as mine:
        return _remove_locked(bus, thread_id) if mine else False


def recorded_paths(bus: Bus) -> list[str]:
    """The thread directories of the recorded workspaces."""
    try:
        return [w["tdir"] for w in bus.workspaces()]
    except Exception:  # an old database without the table: nothing recorded
        return []


def sweep_workspaces(bus: Bus, conf: cfg.Config | None = None, only: str | None = None) -> None:
    """``snapshot.sweep``'s share: a recorded workspace stays while its thread is open
    (open or needs_human), whether or not a job runs (it lives between jobs); one whose thread is
    closed or gone is removed (remove_workspace).  Only records are acted on: nothing under the
    writable root without one is touched.  A held lock is skipped."""
    try:
        recs = bus.workspaces()
    except Exception:  # a database without the table (a head build's worker): nothing recorded
        return
    for rec in recs:
        tid = rec["thread_id"]
        if (only is None or tid == only) and not _thread_open(bus, tid):
            remove_workspace(bus, tid, wait=0)


def prune(bus: Bus, older_than_s: float = 0.0) -> dict:
    """Delete the refs of change threads closed (resolved or cancelled) or gone for at least
    ``older_than_s``, never one an open review (open or needs_human) has as its head or base, and
    remove those threads' workspaces.  The rows stay (provenance).

    Two phases, per thread, under the thread's workspace lock, which publication holds throughout
    (codex-12, codex-14 on #373): a thread whose publication runs is skipped this time.  First, in
    one transaction with the open-review check, the row gets ``pruned_at``: from then on no review
    in that repo may pin its commit unless another ref holds it (Bus._refuse_pruned), and an
    unfinished publication of it stops for good (``publish`` checks under the same lock).  Then the
    ref is deleted, only if it is still a direct ref holding its commit in the pinned git
    directory; a crash in between leaves the row marked with its ref still there, which the next
    prune deletes."""
    now = time.time()
    kept: list[str] = []
    deleted, skipped, removed = [], [], []
    for tid in sorted({p["thread_id"] for p in bus.publications()}):
        with ws_lock(tid, wait=0) as mine:
            if not mine:
                skipped.extend(f"{p['ref']}: its thread's workspace is in use" for p in bus.publications(tid)
                               if p["commit_id"] and not p["pruned_at"])
                continue
            try:
                t = bus.thread(tid)
                closed = t["status"] in ("resolved", "cancelled") and now - t["updated_at"] >= older_than_s
            except BusError:
                closed = True
            if closed:
                # An intent a dead worker left before capturing anything is refused here, under the
                # lock: never captured (and its ref created) by the workspace's removal after this
                # scan (codex-10 on #375).
                for pub in bus.publications(tid):
                    if pub["state"] == "intent" and pub["commit_id"] is None and not pub["pruned_at"]:
                        bus.advance_publication(pub["job_id"], "intent", "refused",
                                                refusal="CHANGE_PRUNED: its thread was pruned before it was captured")
                with bus.tx():
                    in_use = bus.open_review_commits()
                    for pub in bus.publications(tid):
                        if pub["pruned_at"] or not pub["commit_id"]:
                            continue
                        if pub["commit_id"] in in_use:
                            kept.append(pub["ref"])
                        else:
                            bus.mark_pruned(pub["job_id"])
            for pub in bus.publications(tid):
                if not pub["pruned_at"] or not pub["commit_id"]:
                    continue
                try:
                    _verify_gitdir(pub)
                except BusError as e:
                    skipped.append(f"{pub['ref']}: {e.message}")
                    continue
                how = _delete_ref(pub["gitdir"], pub["ref"], pub["commit_id"])
                if how == "deleted":
                    deleted.append(pub["ref"])
                elif how != "absent":
                    skipped.append(f"{pub['ref']}: {how}")
    for rec in bus.workspaces():
        if not _thread_open(bus, rec["thread_id"]) and remove_workspace(bus, rec["thread_id"], wait=0):
            removed.append(rec["thread_id"])
    return {"deleted_refs": deleted, "kept_refs": kept, "skipped_refs": skipped, "removed_workspaces": removed}


def held_elsewhere(pub: dict) -> bool:
    """Whether a ref outside refs/agent-bus/ holds the commit (a branch the user imported it to)."""
    try:
        _verify_gitdir(pub)
        with tempfile.TemporaryDirectory(prefix="agent-bus-ref-") as scratch:
            out = _git(pub["gitdir"], ["for-each-ref", "--format=%(refname)", "--contains", pub["commit_id"]],
                       scratch, _git_env(), check=False).stdout.decode(errors="replace")
    except (BusError, OSError, subprocess.SubprocessError):
        return False
    return any(r and not r.startswith(REF_PREFIX) for r in out.splitlines())


# ---------------------------------------------------------------- the committer

def _git(gitdir: str, args: list[str], scratch: str, env: dict[str, str], stdin: bytes | None = None,
         check: bool = True) -> subprocess.CompletedProcess:
    """git on the user's repository by its git directory, from ``scratch`` (never the
    workspace), with hooks, fsmonitor and the untracked cache off whatever its config says, and no
    replacement objects."""
    argv = [trusted_git(), "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "core.untrackedCache=false", "--git-dir", gitdir, *args]
    out = subprocess.run(argv, cwd=scratch, env=env, input=stdin, capture_output=True, timeout=GIT_TIMEOUT_S)
    if check and out.returncode != 0:
        raise BusError("COMMIT_FAILED", f"git {args[0]} failed ({out.returncode}): "
                                        f"{out.stderr.decode(errors='replace').strip()[:300]}")
    return out


def scan_workspace(ws: str, max_total: int) -> tuple[dict[str, tuple[str, str]], list[str], list[str]]:
    """The workspace's entries, never following a link: {relative path: ("file", mode) or
    ("link", target)}; the problems that make it uncommittable ("<path>: <reason>"); and the caps it
    is past (files, bytes per file, bytes in all).  The walk fails closed: an entry it can't read
    is a problem."""
    entries: dict[str, tuple[str, str]] = {}
    problems: list[str] = []
    top = os.path.realpath(ws)
    files = total = 0
    big: list[str] = []

    def unreadable(e: OSError) -> None:
        problems.append(f"{os.path.relpath(e.filename or top, top)}: unreadable")

    for root, dirs, names in os.walk(top, followlinks=False, onerror=unreadable):
        rel_root = os.path.relpath(root, top)
        for name in sorted(dirs + names):
            rel = name if rel_root == "." else os.path.join(rel_root, name)
            path = os.path.join(root, name)
            if name.lower() in (".git", ".jj"):
                problems.append(f"{rel}: VCS metadata")
                if name in dirs:
                    dirs.remove(name)
                continue
            if "\n" in rel:
                problems.append(f"{rel!r}: newline in a name")
                if name in dirs:
                    dirs.remove(name)
                continue
            try:
                st = os.lstat(path)
            except OSError:
                problems.append(f"{rel}: unreadable")
                continue
            if stat.S_ISDIR(st.st_mode):
                continue
            if stat.S_ISLNK(st.st_mode):
                # Contained both as written and as its whole chain resolves (a link through
                # another link can land elsewhere than its text says).
                target = os.readlink(path)
                lexical = os.path.normpath(os.path.join(root, target))
                chained = os.path.realpath(path)
                if os.path.isabs(target) or not all(_within(p, top) for p in (lexical, chained)):
                    problems.append(f"{rel}: symlink out of the workspace")
                else:
                    entries[rel] = ("link", target)
                    files += 1  # a tree entry like any file, its target's bytes its blob (codex-9)
                    total += len(os.fsencode(target))
                if name in dirs:
                    dirs.remove(name)
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink > 1:
                    problems.append(f"{rel}: hardlink")
                    continue
                entries[rel] = ("file", "100755" if st.st_mode & 0o100 else "100644")
                files += 1
                total += st.st_size
                if st.st_size > MAX_FILE_BYTES:
                    big.append(f"{rel}: over {MAX_FILE_BYTES} bytes")
            else:
                problems.append(f"{rel}: special file")
    if files > MAX_FILES:
        big.append(f"{files} files, over {MAX_FILES}")
    if total > max_total:
        big.append(f"{total} bytes in all, over {max_total}")
    return entries, problems, big


def _read_nofollow(top: str, rel: str) -> bytes | None:
    """``rel``'s bytes, opened one component at a time from ``top`` without following a link, or
    None if it is no longer a single-link regular file there."""
    parts = rel.split(os.sep)
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        f = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        st = os.fstat(f)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_FILE_BYTES:
            return None
        chunks, n = [], 0
        while chunk := os.read(f, 1 << 20):
            n += len(chunk)
            if n > MAX_FILE_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(f)


def build_commit(gitdir: str, base: str, ws: str, thread_id: str, n: int, participant: str,
                 max_total: int, before_write: Callable[[str], None] | None = None) -> str:
    """Commit the workspace's tree on ``base`` in the repository at ``gitdir`` (no ref): the
    commit id, or CaptureRefused (WORKSPACE_REFUSED naming every problem, WORKSPACE_TOO_LARGE
    naming the caps it is past).  Ignored files (the base's and the workspace's .gitignore, the
    user's excludes) are left out of new files; tracked files are always taken, and missing ones
    are deletions.  Nothing in the workspace is run or read as configuration: no git command has
    its cwd there or treats it as a repository, and the blobs are its bytes, unfiltered.

    ``before_write`` is called with the commit's id before the commit object is written (its id is
    hashed first, then the same bytes are written): ``publish`` records it there as a capture, so
    from the moment the commit exists a review can tell it is one, whatever path it reaches the
    repository by (codex-2 on #376)."""
    if not (SHA1.fullmatch(base) and snapshot._ID.fullmatch(thread_id) and PARTICIPANT.fullmatch(participant)):
        raise BusError("BAD_REQUEST", "bad base, thread or participant")
    entries, problems, big = scan_workspace(ws, max_total)
    if problems:
        raise CaptureRefused("WORKSPACE_REFUSED", problems)
    if big:
        raise CaptureRefused("WORKSPACE_TOO_LARGE", big)
    top = os.path.realpath(ws)
    with tempfile.TemporaryDirectory(prefix="agent-bus-commit-") as scratch:
        env = _git_env()
        base_env = {**env, "GIT_INDEX_FILE": os.path.join(scratch, "base.index")}
        tracked = {os.fsdecode(p) for p in _git(gitdir, ["ls-tree", "-r", "-z", "--name-only", base], scratch,
                                                env).stdout.split(b"\0") if p}
        _git(gitdir, ["read-tree", base], scratch, base_env)
        others = _git(gitdir, ["--work-tree", top, "ls-files", "-z", "--others", "--exclude-standard"], scratch,
                      base_env).stdout
        new = {os.fsdecode(p) for p in others.split(b"\0") if p}
        keep = sorted(p for p in entries if p in tracked or p in new)
        shas: dict[str, str] = {}
        if keep:
            # Staged first: a file's bytes read through a no-follow descriptor that must still be a
            # single-link regular file, a link's target as its blob; git hashes the staged copies in
            # one call, never the workspace.
            stage = os.path.join(scratch, "stage")
            os.mkdir(stage, 0o700)
            staged = []
            for i, p in enumerate(keep):
                data = _read_nofollow(top, p) if entries[p][0] == "file" else os.fsencode(entries[p][1])
                if data is None:
                    raise CaptureRefused("WORKSPACE_REFUSED", [f"{p}: changed while it was committed"])
                dest = os.path.join(stage, str(i))
                with open(dest, "wb") as f:
                    f.write(data)
                staged.append(dest)
            out = _git(gitdir, ["hash-object", "-w", "--no-filters", "--stdin-paths"], scratch, env,
                       stdin="".join(d + "\n" for d in staged).encode()).stdout
            shas.update(zip(keep, out.decode().split()))
        info = b"".join(f"{'120000' if entries[p][0] == 'link' else entries[p][1]} {shas[p]}\t".encode()
                        + os.fsencode(p) + b"\0" for p in keep)
        new_env = {**env, "GIT_INDEX_FILE": os.path.join(scratch, "new.index")}
        _git(gitdir, ["update-index", "--add", "-z", "--index-info"], scratch, new_env, stdin=info)
        tree = _git(gitdir, ["write-tree"], scratch, new_env).stdout.decode().strip()
        # The commit-tree object written by hand, so its id is known before it exists: author
        # "<participant> via agent-bus", committer agent-bus, a fixed message (the instructions stay
        # out of git metadata), never signed.
        when = f"{int(time.time())} +0000"
        body = (f"tree {tree}\nparent {base}\n"
                f"author {participant} via agent-bus <agent-bus@localhost> {when}\n"
                f"committer agent-bus <agent-bus@localhost> {when}\n\n"
                f"agent-bus change {thread_id}/{n}\n").encode()
        commit = _git(gitdir, ["hash-object", "-t", "commit", "--stdin"], scratch, env,
                      stdin=body).stdout.decode().strip()
        if before_write is not None:
            before_write(commit)
        written = _git(gitdir, ["hash-object", "-t", "commit", "-w", "--stdin"], scratch, env,
                       stdin=body).stdout.decode().strip()
        if written != commit:
            raise BusError("COMMIT_FAILED", f"git wrote {written}, not the commit {commit} it hashed")
        return commit


def ref_state(gitdir: str, ref: str) -> tuple[str | None, bool]:
    """(the object ``ref`` names, whether it is a symbolic ref), read without following it: a
    symref's own name is what counts, never its target's."""
    with tempfile.TemporaryDirectory(prefix="agent-bus-ref-") as scratch:
        env = _git_env()
        sym = _git(gitdir, ["symbolic-ref", "-q", "--", ref], scratch, env, check=False).returncode == 0
        out = _git(gitdir, ["for-each-ref", "--format=%(refname)%00%(objectname)", "--", ref], scratch, env,
                   check=False).stdout.decode(errors="replace")
    oid = next((line.split("\0", 1)[1] for line in out.splitlines() if line.split("\0", 1)[0] == ref), None)
    return oid, sym


def ref_target(gitdir: str, ref: str) -> str | None:
    """The commit a direct ``ref`` holds; None if it is missing or symbolic."""
    oid, sym = ref_state(gitdir, ref)
    return None if sym else oid


def create_ref(gitdir: str, ref: str, commit: str) -> str:
    """Create ``ref`` at ``commit``, never moving it: "created", "same" (it is already a direct ref
    holding ``commit``) or "conflict" (it holds something else, is a symbolic ref, even one
    resolving to ``commit``, or can't be created).  ``--no-deref`` with the zero old value: git
    acts on the literal name and refuses one that exists, a dangling symref included."""
    if not ref.startswith(REF_PREFIX) or not SHA1.fullmatch(commit):
        raise BusError("BAD_REQUEST", f"{ref}: not an agent-bus ref")
    return _create(gitdir, ref, commit)


IMPORT_PREFIX = "refs/heads/agent-bus/"


def create_branch(gitdir: str, ref: str, commit: str) -> str:
    """`agent-bus change import`'s branch, ``refs/heads/agent-bus/<thread>-<n>``, created as
    ``create_ref`` creates a proposal's ref: never moved, an existing one (or a symref) a
    "conflict"."""
    if not ref.startswith(IMPORT_PREFIX) or not SHA1.fullmatch(commit):
        raise BusError("BAD_REQUEST", f"{ref}: not an agent-bus import branch")
    return _create(gitdir, ref, commit)


def _create(gitdir: str, ref: str, commit: str) -> str:
    oid, sym = ref_state(gitdir, ref)
    if sym or (oid and oid != commit):
        return "conflict"
    if oid == commit:
        return "same"
    with tempfile.TemporaryDirectory(prefix="agent-bus-ref-") as scratch:
        out = _git(gitdir, ["update-ref", "--no-deref", "-m", "agent-bus change", ref, commit, ZERO], scratch,
                   _git_env(), check=False)
    if out.returncode == 0:
        return "created"
    oid, sym = ref_state(gitdir, ref)
    return "same" if (oid == commit and not sym) else "conflict"


def _delete_ref(gitdir: str, ref: str, commit: str) -> str:
    """Delete ``ref`` only if it is still a direct ref holding ``commit``, by its literal name
    (``--no-deref``, compare-and-delete): "deleted", "absent", or why it was left."""
    if not ref.startswith(REF_PREFIX):
        return "not an agent-bus ref"
    oid, sym = ref_state(gitdir, ref)
    if sym:
        return "a symbolic ref, left alone"
    if oid is None:
        return "absent"
    if oid != commit:
        return f"holds {oid}, not its proposal's commit"
    with tempfile.TemporaryDirectory(prefix="agent-bus-ref-") as scratch:
        ok = _git(gitdir, ["update-ref", "--no-deref", "-d", ref, commit], scratch, _git_env(),
                  check=False).returncode == 0
    return "deleted" if ok else "could not be deleted"


def commit_exists(gitdir: str, commit: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="agent-bus-ref-") as scratch:
        return _git(gitdir, ["cat-file", "-e", f"{commit}^{{commit}}"], scratch, _git_env(),
                    check=False).returncode == 0


def diff_summary(gitdir: str, base: str, commit: str) -> dict:
    """The diff stat, counts and a head-and-tail excerpt of ``base..commit``, with no external
    diff or textconv (nothing a .gitattributes names runs).  The full diff is always the ref."""
    flags = ["--no-ext-diff", "--no-textconv", "--no-color", "--no-renames"]
    with tempfile.TemporaryDirectory(prefix="agent-bus-diff-") as scratch:
        env = _git_env()
        stat_out = _git(gitdir, ["diff", *flags, "--stat", base, commit], scratch, env).stdout.decode(errors="replace")
        num = _git(gitdir, ["diff", *flags, "--numstat", "-z", base, commit], scratch, env).stdout
        argv = [trusted_git(), "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "--git-dir", gitdir, "diff", *flags, base, commit]
        head, tail, n = bytearray(), bytearray(), 0
        half = MAX_DIFF_EXCERPT // 2
        with subprocess.Popen(argv, cwd=scratch, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
            assert p.stdout is not None
            while chunk := p.stdout.read(1 << 16):
                n += len(chunk)
                room = half - len(head)
                if room > 0:
                    head += chunk[:room]
                    chunk = chunk[room:]
                tail = (tail + chunk)[-half:]
    if n <= MAX_DIFF_EXCERPT:
        excerpt = (bytes(head) + bytes(tail)).decode(errors="replace")
    else:
        excerpt = (bytes(head).decode(errors="replace") + f"\n[... {n - len(head) - len(tail)} bytes cut ...]\n"
                   + bytes(tail).decode(errors="replace"))
    files = ins = dels = 0
    for rec in [r for r in num.split(b"\0") if b"\t" in r]:
        a, d, *_ = rec.split(b"\t")
        files += 1
        ins += int(a) if a.isdigit() else 0
        dels += int(d) if d.isdigit() else 0
    return {"diff_stat": stat_out.strip(), "diff_excerpt": excerpt, "files_changed": files, "insertions": ins,
            "deletions": dels}


# ---------------------------------------------------------------- publication

@dataclass
class TurnOutcome:
    """What a change turn produced, besides its files: everything change_proposal posts."""
    reply: str
    partial: bool = False
    partial_reason: str | None = None
    usage: dict = field(default_factory=dict)
    session_id: str | None = None


@contextmanager
def _held() -> Iterator[bool]:
    yield True


def _checkpoint(stage: str) -> None:
    """Called after each durable publication step (tests crash here)."""


def _park(bus: Bus, thread_id: str, why: str) -> None:
    with bus.tx():
        bus.transition(thread_id, "needs_human", ("open",))
        bus.post(thread_id, SYSTEM, why, kind="status")


LOST_REPLY = ("(agent-bus stopped before this turn's reply was recorded: the change is the workspace as the turn "
              "left it)")


def recover_publications(bus: Bus, thread_id: str, max_total: int) -> list[str]:
    """Finish every publication of the thread a dead worker left unfinished (``intent`` or
    ``ref_written``), each by its own job's row, as ``publish`` replays it: called with the
    workspace lock held, after settle_scopes, before any turn may change the workspace again or
    it is removed (codex-3 on #375).  An ``intent`` whose capture can no longer be made from the
    workspace its turn wrote (gone or replaced) is marked refused: nothing else could be
    published as that turn's.  A capture made here, never by the turn's job, has lost the turn's
    reply and is marked partial.  Returns what couldn't be finished (a ref conflict parks the
    thread, as ``publish`` does)."""
    problems: list[str] = []
    for pub in bus.publications(thread_id):
        if pub["state"] not in ("intent", "ref_written") or pub["pruned_at"]:
            continue
        outcome = TurnOutcome(reply=LOST_REPLY, partial=True,
                              partial_reason="agent-bus stopped before recording how the turn ended")
        try:
            publish(bus, pub["job_id"], thread_id, pub["participant"], outcome, max_total, locked=True)
        except CaptureRefused:
            continue  # marked refused by publish
        except BusError as e:
            if pub["state"] == "intent" and pub["commit_id"] is None and e.code in ("BAD_REQUEST", "WORKSPACE_GONE"):
                bus.advance_publication(pub["job_id"], "intent", "refused", refusal=f"{e.code}: {e.message}")
                continue
            problems.append(f"{pub['ref']}: {e.code}: {e.message}")
    return problems


def proposal_message(pub: dict) -> tuple[str, dict]:
    """change_proposal's body and data, from the publication row alone."""
    who = pub["participant"]
    usage = json.loads(pub["usage"] or "{}") or {}
    data = {"job_id": pub["job_id"], "ref": pub["ref"], "commit": pub["commit_id"], "base": pub["base"],
            "n": pub["n"], "files_changed": pub["files_changed"], "insertions": pub["insertions"],
            "deletions": pub["deletions"], "partial": bool(pub["partial"]), "participant": who}
    if pub["partial_reason"]:
        data["partial_reason"] = pub["partial_reason"]
    data.update({f"usage_{k}": v for k, v in usage.items()
                 if isinstance(v, (int, float, str)) and not isinstance(v, bool)})
    partial = f" (partial: {pub['partial_reason'] or 'the turn did not finish'})" if pub["partial"] else ""
    body = (f"{who} proposes change {pub['n']}{partial}: `{pub['ref']}` at {pub['commit_id']}, on {pub['base']}. "
            "It is never pushed or merged; review it by commit id.\n\n"
            f"{who}'s reply:\n{wrap_peer(who, pub['reply'] or '')}\n\n"
            f"git diff --stat:\n{wrap_peer(who, pub['diff_stat'] or '(no changes)')}\n\n"
            f"The diff (excerpt; the whole change is the ref):\n{wrap_peer(who, pub['diff_excerpt'] or '')}")
    return body, data


def publish(bus: Bus, job_id: str, thread_id: str, participant: str, outcome: TurnOutcome,
            max_total: int, locked: bool = False) -> dict:
    """Publish a finished (quiescent) change turn: commit the thread's workspace, create
    ``refs/agent-bus/<thread>/<n>`` and post change_proposal, through a ``change_publications``
    row keyed by the job, so the same job replayed after a crash at any point reconciles instead
    of repeating: at ``intent`` without a commit it captures again; with one, it creates the ref
    (or finds it holding that commit); at ``ref_written`` it posts from the row's recorded inputs;
    at ``posted`` it only returns.  A ref holding anything else parks the thread (needs_human) and
    is never moved.  Returns the row, at ``posted``.  The job is to be acknowledged only after.
    A job that already published (or was refused) gets that answer whatever became of the thread
    and its workspace since (codex-7 on #373); every ref change first checks the git directory
    pinned when the publication began.

    A new publication's ``intent`` is recorded only while neither its job nor its thread is
    cancelled, in one transaction (``Bus.begin_publication``), and ``Bus.cancel_thread`` cancels
    both in one too: a cancel lands either before the capture (CANCELLED, nothing published) or
    after the intent is recorded, and the proposal then goes out.  ``locked``: the caller already
    holds the thread's workspace lock (a change job holds it from its turn through publication)."""
    pub = bus.publication(job_id)
    if pub is None:
        rec = bus.workspace(thread_id)
        if not rec:
            raise BusError("BAD_REQUEST", f"{thread_id} has no workspace")
        if rec["dev"] is None:
            raise BusError("WORKSPACE_GONE", f"{thread_id}'s workspace was never finished")
        pub = bus.begin_publication(job_id, thread_id, participant, rec["base"], rec["dev"], rec["ino"],
                                    rec["repo"], rec["gitdir"], rec["gitdir_dev"], rec["gitdir_ino"])
    if pub["state"] == "posted":
        return pub
    if pub["state"] == "refused":
        raise BusError("WORKSPACE_REFUSED", pub["refusal"] or "the capture was refused")
    gitdir = pub["gitdir"]
    with (_held() if locked else ws_lock(thread_id)) as mine:
        if not mine:
            raise BusError("THREAD_BUSY", f"{thread_id}'s workspace is in use")
        pub = bus.publication(job_id)  # prune marks only under this lock: what it says now holds
        while True:
            state = pub["state"]
            if state == "posted":
                return pub
            if state == "refused":
                raise BusError("WORKSPACE_REFUSED", pub["refusal"] or "the capture was refused")
            if pub["pruned_at"]:
                raise BusError("CHANGE_PRUNED", f"{pub['ref']} was pruned before it was published")
            if state == "intent" and pub["commit_id"] is None:
                rec = bus.workspace(thread_id)
                if not rec or (rec["dev"], rec["ino"]) != (pub["ws_dev"], pub["ws_ino"]) \
                        or (rec["gitdir_dev"], rec["gitdir_ino"]) != (pub["gitdir_dev"], pub["gitdir_ino"]):
                    raise BusError("BAD_REQUEST", f"{thread_id}'s workspace isn't the one this job's turn wrote")
                verify_workspace(rec)
                try:
                    commit = build_commit(gitdir, pub["base"], rec["path"], thread_id, pub["n"], participant,
                                          max_total, before_write=lambda cid: bus.record_capture(
                                              cid, job_id, thread_id, pub["n"]))
                except CaptureRefused as e:
                    bus.advance_publication(job_id, "intent", "refused", refusal=f"{e.code}: {e.message}")
                    raise
                inputs = {"commit_id": commit, "reply": (outcome.reply or "")[:MAX_REPLY_CHARS],
                          "partial": int(outcome.partial), "partial_reason": outcome.partial_reason,
                          "usage": outcome.usage or {}, "session_id": outcome.session_id,
                          **diff_summary(gitdir, pub["base"], commit)}
                bus.set_publication_inputs(job_id, inputs)
                _checkpoint("inputs")
            elif state in ("intent", "ref_written"):
                commit = pub["commit_id"]
                _verify_gitdir(pub)
                if state == "intent" and not commit_exists(gitdir, commit):
                    bus.clear_publication_commit(job_id, commit)  # collected before its ref: capture again
                else:
                    how = create_ref(gitdir, pub["ref"], commit)
                    if how == "conflict":
                        _park(bus, thread_id, f"agent-bus could not publish change {pub['n']}: `{pub['ref']}` "
                                              f"already holds something other than {commit}, and it is never "
                                              "moved. Look at the ref, then delete it or cancel the thread.")
                        raise BusError("REF_CONFLICT", f"{pub['ref']} holds another commit")
                    _checkpoint("ref")
                    if state == "intent":
                        bus.advance_publication(job_id, "intent", "ref_written")
                        _checkpoint("ref_written")
                    else:
                        body, data = proposal_message(pub)
                        bus.post_change_proposal(job_id, body, data)  # only while not pruned, atomically
                        _checkpoint("posted")
            else:
                raise BusError("BAD_REQUEST", f"unknown publication state {state!r}")
            pub = bus.publication(job_id)
