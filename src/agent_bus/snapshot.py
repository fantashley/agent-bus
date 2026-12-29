"""Read-only snapshots of a review's pinned head (#111).

A reviewer reads files from the repository's working copy, which may have moved on from the
commit under review.  Peers with a shell get git/jj commands for the pinned commits (#93,
#76), but Antigravity has only read_file and Copilot only view/grep/glob.  So before a review
turn the worker writes the head's tree into a directory of agent-bus's own state, which every
peer can read (the turn's working directory for Codex and agy when it is full, #249; else an
added directory, or Codex's read-only sandbox, which reads everywhere):

    <state>/snapshots/<thread id>/<head commit id>/   the files, read-only
    <state>/snapshots/<thread id>/<head commit id>.json   what is in it

The files come from ``git cat-file --batch``: exactly the commit's blobs, with no checkout
filters, export-subst or other conversions (``git archive`` applies those, and a filter is an
external command), and without untracked or ignored files such as node_modules.  A snapshot
is reused by the pass's later turns on the same head, replaced when the head moves, and
removed once no job runs on the thread (``sweep``, which every worker also runs when it
starts, so a crashed worker's snapshots don't stay).  A worker holds its thread's snapshot
(``hold``) from its first turn on it until its job ends, and a sweep never removes a held one,
whatever it makes of the thread (#164): the hold is a lock, so it goes with a crashed worker.
A new head's build, or a rebuild of the same head, never removes a copy another worker's turn
still reads either: each worker also holds the head it reads (``<head>.hold``, taken under the
thread's lock), and a held copy stays until the next build or sweep after its job ends (#166).
(A worker from a build before #164/#166 doesn't know these locks: during an upgrade it can
still remove a copy in use, once.)
A tree over the size cap gets a sparse snapshot: the changed files and the other files in
their directories; if even that is over, no snapshot, and the prompt says files on disk may
not match the head.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

from . import config as cfg
from . import procinfo

# The most files a snapshot holds (the byte cap is config: max_snapshot_bytes).
MAX_FILES = 50_000
# Commit and thread ids name directories, so only plain ones do.
_ID = re.compile(r"[0-9A-Za-z_-]{1,128}")
# A review of a repository's first commit (#295) is pinned on this base: jj's root() commit,
# which git has no object for, so git diffs from its empty tree instead.
ROOT_COMMIT = "0" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def git_base(base: str) -> str:
    """``base`` as git should diff from it: the empty tree for ROOT_COMMIT, else the commit
    (``^{commit}``: a tree or blob id is not a reviewable commit)."""
    return EMPTY_TREE if base == ROOT_COMMIT else f"{base}^{{commit}}"


# How long a turn waits for another worker's build of its thread's snapshot.
LOCK_WAIT_S = 60
# How long the git commands that read the tree may take.
GIT_TIMEOUT_S = 300


@dataclass
class Snapshot:
    """A pinned head's snapshot, or why there is none (``path`` None)."""
    head: str
    path: str | None = None
    # "full", "sparse" (the tree is over the cap: changed files and their directories only),
    # "over_cap" (even that is over: no snapshot) or "failed".
    mode: str = "failed"
    files: list[str] = field(default_factory=list)  # every path it holds, sorted
    changed: list[str] = field(default_factory=list)  # the change's files that exist at head
    tree_files: int = 0  # files in the head's whole tree
    skipped: int = 0  # symlinks out of the tree and submodules, left out
    reason: str = ""
    # This caller's shared lock on the head's copy (#166), to ``release`` when its job ends.
    hold: int | None = field(default=None, repr=False, compare=False)


def root() -> Path:
    """Per bus database: workers on another database (AGENT_BUS_DB) sharing the state
    directory never see, or sweep, this one's snapshots."""
    db = os.path.realpath(cfg.db_path())
    return cfg.state_dir() / "snapshots" / hashlib.sha256(os.fsencode(db)).hexdigest()[:16]


@contextmanager
def _locked(thread_id: str, wait: float | None = None, cancelled: Callable[[], bool] | None = None):
    """Holds the thread's snapshot lock: making or reusing a snapshot, and a sweep's decision
    to remove it with the removal itself, never interleave.  Yields False if someone else
    still holds it after ``wait`` seconds (0: a sweep skips a snapshot being built; a stuck
    old worker's build never blocks a retry's turn for long), or once ``cancelled()`` says
    the job waiting for it was cancelled, even if it got the lock (#113)."""
    locks = root() / ".locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(locks / f"{thread_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + (LOCK_WAIT_S if wait is None else wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline or (cancelled is not None and cancelled()):
                    yield False
                    return
                time.sleep(0.2)
        if cancelled is not None and cancelled():  # cancelled while it waited, or just as it got it
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _git_env(repo: str) -> dict[str, str] | None:
    """The environment git reads ``repo``'s objects with, or None if it can't: a git repo or a
    colocated jj one as it is, a jj repo that isn't colocated through its backing git store.
    Replacement objects (refs/replace) are ignored, so the bytes are the pinned ids' own."""
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1")
    if os.path.exists(os.path.join(repo, ".git")) or cfg.vcs(repo) == "git":
        return env
    if cfg.vcs(repo) != "jj":
        return None
    try:
        out = subprocess.run(["jj", "git", "root", "--ignore-working-copy"], cwd=repo, capture_output=True,
                             text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    env["GIT_DIR"] = out.stdout.strip()
    return env


def partial_clone(repo: str, timeout: float = 10) -> bool:
    """Whether ``repo``'s git store may be a partial clone: extensions.partialClone, or any
    remote's promisor or partialCloneFilter setting, whatever its value (codex-1 of #211).  Some
    blobs may be missing there, and git grep fetches them from the remote before searching,
    whatever GIT_NO_LAZY_FETCH says.  True if the configuration can't be read in ``timeout``
    seconds."""
    env = _git_env(repo)
    if env is None or timeout <= 0:
        return True
    try:
        out = subprocess.run(["git", "config", "--get-regexp",
                              r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$"],
                             cwd=repo, env=env, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return True
    # Exit 1: no such key.  Anything else that isn't 0 is an error.
    return out.returncode != 1


def _git(repo: str, env: dict, *argv: str) -> bytes | None:
    try:
        out = subprocess.run(["git", *argv], cwd=repo, env=env, capture_output=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


@dataclass
class _Entry:
    mode: str
    kind: str
    oid: str
    size: int
    path: str


def _tree(repo: str, env: dict, head: str) -> list[_Entry] | None:
    out = _git(repo, env, "ls-tree", "-r", "-l", "-z", "--full-tree", f"{head}^{{tree}}")
    if out is None:
        return None
    entries = []
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        parts = meta.split()
        if len(parts) != 4:
            return None
        mode, kind, oid, size = (p.decode() for p in parts)
        entries.append(_Entry(mode, kind, oid, int(size) if size.isdigit() else 0, os.fsdecode(path)))
    return entries


def tracked(repo: str) -> Snapshot | None:
    """The files of ``repo``'s checked-out commit, for a discussion's file list (#186): git's
    HEAD, or in a jj repository the working-copy commit as jj last recorded it (read with
    --ignore-working-copy, so nothing is snapshotted).  A Snapshot with no ``path`` that only
    carries ``files`` (sorted, at most MAX_FILES), for listing(); None if they can't be read."""
    env = _git_env(repo)
    if env is None:
        return None
    # Lazy fetching is off for this optional list (codex-2), for every git call (#190).
    env = {**env, "GIT_NO_LAZY_FETCH": "1"}
    if cfg.vcs(repo) != "jj":
        head = _git(repo, env, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        rev = head.decode().strip() if head else ""
    else:
        try:
            out = subprocess.run(["jj", "log", "--ignore-working-copy", "--no-graph", "--color=never", "-r", "@",
                                  "-T", "commit_id"], cwd=repo, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", out.stdout.strip()):
            return None
        rev = out.stdout.strip()
    if not rev:
        return None
    # Names only: ls-tree's -l reads every blob's size, which in a partial clone would fetch
    # the missing ones.
    out = _git(repo, env, "ls-tree", "-r", "-z", "--name-only", "--full-tree",
               f"{rev}^{{tree}}")
    if out is None:
        return None
    files = sorted(os.fsdecode(p) for p in out.split(b"\0") if p)[:MAX_FILES]
    return Snapshot(head=rev, files=files, tree_files=len(files))


def _safe(path: str) -> bool:
    parts = path.split("/")
    return bool(path) and not path.startswith("/") and all(
        p not in ("", ".", "..") and p.lower() != ".git" and "\0" not in p for p in parts)


def _parent(path: str) -> str:
    return str(PurePosixPath(path).parent) if "/" in path else ""


def _inside(path: str, target: str) -> bool:
    """Whether symlink ``path`` -> ``target`` stays inside the snapshot."""
    if not target or target.startswith("/") or "\0" in target:
        return False
    norm = os.path.normpath(os.path.join(_parent(path), target))
    return not (norm == ".." or norm.startswith("../") or norm.startswith("/"))


def ensure(repo: str, thread_id: str, base: str, head: str, max_bytes: int,
           cancelled: Callable[[], bool] | None = None) -> Snapshot:
    """The snapshot of ``head`` for ``thread_id``, made now or reused.  Never raises for a
    repository problem: a Snapshot without a path says why there is none.  ``cancelled``
    stops a wait for another worker's lock early.  One with a path comes with ``hold``, the
    caller's shared lock on that head's copy (#166): the caller owns it and ``release``s it
    when its job ends; until then no other build removes or rebuilds the copy."""
    snap = Snapshot(head=head)
    if not (_ID.fullmatch(head) and _ID.fullmatch(thread_id) and _ID.fullmatch(base)):
        snap.reason = "the base, head or thread id can't name a directory"
        return snap
    if max_bytes <= 0:
        snap.mode, snap.reason = "over_cap", "snapshots are turned off (max_snapshot_bytes is 0)"
        return snap
    with _locked(thread_id, cancelled=cancelled) as mine:
        if not mine:
            snap.reason = ("the review was cancelled" if cancelled is not None and cancelled()
                           else "another worker is still writing it")
            return snap
        return _ensure(repo, thread_id, base, head, max_bytes, snap)


def _head_hold(tdir: Path, head: str, op: int) -> int | None:
    """``head``'s hold lock in ``tdir``, taken with ``op`` (LOCK_SH or LOCK_EX), or None if
    another worker's turn holds it.  Only ever taken, and the file only removed, under the
    thread's lock, so a removed hold file is never one somebody is about to lock."""
    try:
        fd = os.open(tdir / f"{head}.hold", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, op | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _ensure(repo: str, thread_id: str, base: str, head: str, max_bytes: int, snap: Snapshot) -> Snapshot:
    tdir = root() / thread_id
    final, meta = tdir / head, tdir / f"{head}.json"
    tdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if final.is_dir() and meta.is_file():
        try:
            data = json.loads(meta.read_text())
            # Reused only for the same base (a sparse one's directories, and the changed
            # files, depend on it) and while it still fits the cap.
            # A sparse one only while the whole tree is still over the cap.
            if (data["base"] == base and data["bytes"] <= max_bytes
                    and (data["mode"] == "full" or data["tree_bytes"] > max_bytes
                         or data["tree_files"] > MAX_FILES)):
                reused = Snapshot(head=head, path=str(final), mode=data["mode"], files=data["files"],
                                  changed=data["changed"], tree_files=data["tree_files"], skipped=data["skipped"])
                # Shared: only a rebuild takes it exclusively, under the lock this caller holds.
                reused.hold = _head_hold(tdir, head, fcntl.LOCK_SH)
                if reused.hold is not None:
                    return reused
        except (OSError, ValueError, KeyError, TypeError):
            pass  # rebuilt below
    # A rebuild of this head replaces it in place: not while another worker's turn reads it.
    mine = _head_hold(tdir, head, fcntl.LOCK_EX)
    if mine is None:
        snap.reason = "another worker's turn is still reading an earlier snapshot of this head"
        return snap
    try:
        built = _build(repo, tdir, base, head, max_bytes, snap)
        if built.path:
            fcntl.flock(mine, fcntl.LOCK_SH)  # nobody else can take it: we hold the thread's lock
            built.hold, mine = mine, None
        return built
    finally:
        if mine is not None:
            os.close(mine)


def _build(repo: str, tdir: Path, base: str, head: str, max_bytes: int, snap: Snapshot) -> Snapshot:
    final, meta = tdir / head, tdir / f"{head}.json"
    remove(final)
    meta.unlink(missing_ok=True)
    # One head per thread: an earlier head's copy goes, unless a turn of another worker (one
    # that lost its lease, say) still reads it (#166); a crashed build's leftovers go too.
    for name in {p.name.split(".")[0] for p in tdir.iterdir() if not p.name.startswith(".")} - {head}:
        fd = _head_hold(tdir, name, fcntl.LOCK_EX)
        if fd is None:
            continue
        try:
            remove(tdir / name)
            (tdir / f"{name}.json").unlink(missing_ok=True)
            (tdir / f"{name}.hold").unlink(missing_ok=True)
        finally:
            os.close(fd)
    for p in tdir.iterdir():
        if p.name.startswith(".tmp-"):
            remove(p)
    env = _git_env(repo)
    entries = _tree(repo, env, head) if env is not None else None
    if entries is None:
        snap.reason = "git could not read the head commit's tree"
        return snap
    blobs = [e for e in entries if e.kind == "blob" and _safe(e.path)]
    snap.skipped = len(entries) - len(blobs)
    snap.tree_files = len(blobs)
    paths = {e.path for e in blobs}
    names = _git(repo, env, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                 git_base(base), f"{head}^{{commit}}", "--")
    touched = [os.fsdecode(n) for n in (names or b"").split(b"\0") if n]
    snap.changed = sorted(p for p in touched if p in paths)

    def fits(chosen: list[_Entry]) -> bool:
        return len(chosen) <= MAX_FILES and sum(e.size for e in chosen) <= max_bytes

    chosen, snap.mode = blobs, "full"
    if not fits(chosen):
        dirs = {_parent(p) for p in touched}  # a deleted file's directory too
        chosen, snap.mode = [e for e in blobs if _parent(e.path) in dirs], "sparse"
        if names is None or not chosen or not fits(chosen):
            snap.mode = "over_cap"
            snap.reason = (f"the head's tree ({len(blobs)} files) is over agent-bus's snapshot size cap"
                           + ("" if names is None else ", even for the changed files' directories alone"))
            return snap
    tmp = tdir / f".tmp-{uuid.uuid4().hex}"
    try:
        snap.skipped += _write(repo, env, tmp, chosen)
        snap.files = sorted(e.path for e in chosen if (tmp / e.path).is_symlink() or (tmp / e.path).exists())
        _read_only(tmp)
        data = {"mode": snap.mode, "files": snap.files, "changed": snap.changed, "tree_files": snap.tree_files,
                "skipped": snap.skipped, "base": base, "bytes": sum(e.size for e in chosen),
                "tree_bytes": sum(e.size for e in blobs)}
        part = tdir / f".tmp-{uuid.uuid4().hex}.json"
        part.write_text(json.dumps(data))
        os.replace(part, meta)
        os.rename(tmp, final)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        remove(tmp)
        snap.mode, snap.reason = "failed", f"the snapshot could not be written: {e}"
        return snap
    snap.path = str(final)
    return snap


def _write(repo: str, env: dict, dest: Path, chosen: list[_Entry]) -> int:
    """Write ``chosen`` blobs under ``dest`` (new) exactly as committed; returns how many
    symlinks were left out.  Regular files first, symlinks last, so nothing is ever written
    through a symlink; one that points out of the snapshot is left out."""
    dest.mkdir(mode=0o700)
    links = []
    proc = subprocess.Popen(["git", "cat-file", "--batch"], cwd=repo, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def feed() -> None:
        try:
            for e in chosen:
                proc.stdin.write(e.oid.encode() + b"\n")
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    timer = threading.Timer(GIT_TIMEOUT_S, proc.kill)
    timer.start()
    try:
        for e in chosen:
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise ValueError(f"git cat-file gave no blob for {e.path}")
            size = int(header[2])
            body = proc.stdout.read(size)
            proc.stdout.read(1)  # the newline after each object
            if len(body) != size:
                raise ValueError(f"git cat-file stopped short at {e.path}")
            if e.mode == "120000":
                links.append((e.path, os.fsdecode(body)))
                continue
            target = dest / e.path
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(body)
                os.fchmod(f.fileno(), 0o555 if e.mode == "100755" else 0o444)
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
        feeder.join(5)
    skipped = 0
    made: list[Path] = []
    for path, target in links:
        if not _inside(path, target):
            skipped += 1
            continue
        link = dest / path
        link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.symlink(target, link)
        made.append(link)
    # The text check can't see through other links (a/.. after a link a -> x/y is x, not the
    # top), so check each one as the filesystem resolves it, and again after a removal.
    top = os.path.realpath(dest)
    while True:
        out = [link for link in made if os.path.commonpath([top, os.path.realpath(link)]) != top]
        if not out:
            return skipped
        for link in out:
            link.unlink()
            made.remove(link)
            skipped += 1


def _read_only(top: Path) -> None:
    for d, _, _ in list(os.walk(top)):  # listed first: chmod needs only search access after
        os.chmod(d, 0o555)


def _unlock(parent: int | None, name: str) -> None:
    """Make directory ``name`` (relative to the open directory ``parent``) and every directory
    under it accessible, walking by descriptor and never through a symlink: a command that
    outlived its turn may still be swapping entries in its copy (#17)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        try:
            os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
        except (NotImplementedError, ValueError):
            # Linux without fchmodat2 (Python < 3.13, an older kernel): NotImplementedError, or
            # ValueError when dir_fd is given too.
            fd = os.open(name, getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                os.chmod(f"/proc/self/fd/{fd}", 0o700)  # that very directory, never a symlink's target
            finally:
                os.close(fd)
        fd = os.open(name, flags, dir_fd=parent)
    except OSError:
        return
    try:
        with os.scandir(fd) as it:
            subdirs = [e.name for e in it if e.is_dir(follow_symlinks=False)]
        for sub in subdirs:
            _unlock(fd, sub)
    except OSError:
        pass
    finally:
        os.close(fd)


def remove(path: Path) -> bool:
    """Remove a snapshot (read-only directories included), or anything else under root(),
    work_root() or a read slot: a writable copy's commands may have left a directory unreadable (mode 000), so
    each directory is made accessible first (``_unlock``).  Returns whether it is gone."""
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
            return True
        _unlock(None, str(path))
        shutil.rmtree(path, ignore_errors=True)
    except (OSError, RecursionError):
        pass
    return not os.path.lexists(path)


def work_root() -> Path:
    """Where writable copies go (#17): beside agent-bus's state, not in it, so a turn's commands
    can be kept out of the state (its database, other threads' snapshots) and out of this
    directory as a whole, with only their own copy writable.  Per bus database, like root()."""
    state = cfg.state_dir()
    return state.with_name(state.name + "-work") / root().name


def work_copy(snap: Snapshot, thread_id: str) -> str:
    """A new disposable, writable copy of ``snap`` (a full one) for one peer CLI run that may run
    commands (#17): ``<work_root>/<thread>/<random>``, never the system temp directory.  The
    snapshot's own symlinks (all inside it, see _write) are kept as links.  The caller removes it
    with ``remove`` once the run's processes are gone; a crashed worker's copy goes in ``sweep``
    with the thread's snapshots, never while a worker holds the thread (``hold``).  Raises
    OSError if it can't be made."""
    if not (snap.path and _ID.fullmatch(thread_id)):
        raise OSError("no snapshot to copy")
    work = work_root() / thread_id
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = work / uuid.uuid4().hex
    copy_writable(snap.path, dest)
    # Its real location: the turn's masks are by real location too (#17).
    real = os.path.realpath(dest)
    copy_tmp(real)
    return real


# The commands' temporary directory in a work copy (#374) starts with this, then the start of the
# copy's own name (``tmp_names``).
TMP_PREFIX = ".agent-bus-tmp-"


def tmp_names(copy: str) -> tuple[str, ...]:
    """The names ``copy_tmp`` tries in the work copy ``copy``, in order.  Each carries the start
    of the copy's own directory name, which ``work_copy`` draws at random after the head is
    pinned (48 random bits of it), so the head can't hold a directory of that name for the
    commands' scratch files to land in (#387, codex-1 of #386's review: a tracked
    ``.agent-bus-tmp`` was reused).  The later names are for one a command replaced with a file
    or a symlink."""
    first = TMP_PREFIX + os.path.basename(os.path.normpath(copy))[:12]
    return (first, first + "-1", first + "-2")


def copy_tmp(copy: str, make: bool = True) -> str | None:
    """The directory in the work copy ``copy`` that a turn's commands get as TMPDIR, TMP and TEMP
    (#374: /tmp isn't writable for Codex's commands, and a test's subprocess found "No usable
    temporary directory"), made if it isn't there (unless ``make`` is false).  Inside the copy, so
    nothing more is writable than before, and it goes with the copy.  Never a symlink or a file of
    that name (one a command put there): the next name then (``tmp_names``).  None if there
    is none."""
    for name in tmp_names(copy):
        path = os.path.join(copy, name)
        try:
            if make:
                os.mkdir(path, 0o700)
                return path
        except FileExistsError:
            pass
        except OSError:
            return None
        try:
            if stat.S_ISDIR(os.lstat(path).st_mode):
                return path
        except OSError:
            pass
    return None


def copy_writable(src: str | os.PathLike, dest: str | os.PathLike) -> None:
    """Copy a snapshot to ``dest`` (which must not exist) as plain owner-only files: directories
    0700, files 0600 or 0700 by their executable bit, its symlinks kept as links.  Removes what it
    made and raises OSError if it can't be made (``work_copy``, and a change workspace, #17)."""
    try:
        shutil.copytree(src, dest, symlinks=True)
        for d, dirs, files in os.walk(dest):
            os.chmod(d, 0o700)
            for f in files:
                p = os.path.join(d, f)
                if not os.path.islink(p):
                    os.chmod(p, 0o700 if os.stat(p).st_mode & 0o100 else 0o600)
    except (OSError, shutil.Error) as e:
        remove(Path(dest))
        raise OSError(f"the writable copy could not be made: {e}") from e


# ------------------------------------------------------------- read slots (#17, t-a588ce)
#
# A review turn that runs commands can't read agent-bus's state, where the read repos' and
# upstream files' copies are (codex masks the whole state; a read grant under a mask isn't
# re-exposed, codex 0.175.0).  So a job whose reviewers may run commands takes one of a fixed
# pool of slots beside the state, shared by every bus database there, and puts copies of those
# copies in it:
#
#     <state>-read/<k>/r<i>/   read repo i's files, read-only
#     <state>-read/<k>/u/      the upstream source files, read-only
#
# The slots are made once and never removed, so a command turn's profile can mask every slot but
# its own by exact path, and that mask also covers what another job publishes there later.  A
# slot is a job's while its worker holds the slot's lock, or a CLI it started runs (both
# recorded in the state, under ``read-slots``); it is emptied when
# taken and when given back, so a crashed worker's leftovers go with the next job to take it, or
# with a sweep.  One that can't be emptied, or isn't this user's own directory, is never used.

# How many jobs at once may run commands with read repos or upstream files.
READ_SLOTS = 16


def slot_root() -> Path:
    """The read slots' directory, beside agent-bus's state (not in it: the state is masked)."""
    state = cfg.state_dir()
    return state.with_name(state.name + "-read")


def slot_top() -> str:
    """The slots' directory by its real location (the masks are by real location), all but its
    own name resolved: a symlink there is never followed (codex-3, ``_pool_ok``)."""
    top = slot_root()
    return os.path.join(os.path.realpath(top.parent), top.name)


def slot_paths() -> list[str]:
    """Every slot, by its real location."""
    return [os.path.join(slot_top(), str(k)) for k in range(READ_SLOTS)]


@dataclass
class Slot:
    """A read slot this job holds: ``path``, its number, its lock's descriptor, and the token
    of this allocation (``take_slot``; a command grant names it: codex-3)."""
    path: str
    fd: int = field(repr=False)
    k: int = 0
    owner: str = ""


def _own_dir(path: str) -> bool:
    """Whether ``path`` is a directory of this user's, not a symlink to one (codex-3): a slot
    is only ever emptied, or handed out, if it is."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()


def _pool_ok() -> bool:
    """Whether the slots' directory is this user's own, not a symlink to another (codex-3)."""
    return _own_dir(slot_top())


def _procs(k: int) -> Path:
    return cfg.state_dir() / "read-slots" / f"{k}.procs"


def _registry(procs: str) -> tuple[str, str]:
    """A slot's owner token file and its registration lock, beside its busy record ``procs``."""
    base = procs[: -len(".procs")] if procs.endswith(".procs") else procs
    return base + ".owner", base + ".reg"


@contextmanager
def _registering(procs: str):
    fd = os.open(_registry(procs)[1], os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def register_process(procs: str, owner: str, pid: int, start: str) -> None:
    """Record a process (a command sandbox, broker.py) on a slot's busy record ``procs``, if the
    slot is still the allocation ``owner`` names (codex-3): under the slot's registration lock,
    which ``take_slot`` holds while it checks the record and hands the slot to a new owner.  So
    the process is either recorded before a new taker looks (which then passes the slot over), or
    refused.  Raises OSError when it isn't recorded."""
    with _registering(procs):
        try:
            current = Path(_registry(procs)[0]).read_text().strip()
        except OSError as e:
            raise OSError("the read slot's allocation can't be checked") from e
        if not owner or current != owner:
            raise OSError("the read slot has gone to another job")
        fd = os.open(procs, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(f"{pid} {start}\n")


def _new_owner(procs: str) -> str:
    """A new allocation token for the slot whose busy record is ``procs`` (under its registration
    lock): grants naming the old one can register nothing on it any more."""
    owner = uuid.uuid4().hex
    tmp = _registry(procs)[0] + ".tmp"
    Path(tmp).unlink(missing_ok=True)
    Path(tmp).write_text(owner)
    os.replace(tmp, _registry(procs)[0])
    return owner


def procs_path(slot: Slot) -> str:
    """Where ``slot``'s busy record is: named in a command grant (broker.py), whose MCP server may
    run with another state directory than the worker (codex-5)."""
    return str(_procs(slot.k))


def note_process(slot: Slot, pid: int) -> None:
    """Record a turn's CLI process (by pid and start time) as reading ``slot`` (codex-1): the
    slot stays taken while it lives, even if the worker dies first.  Its commands can't outlive
    it (codex's bubblewrap runs them in a pid namespace of their own, with --die-with-parent),
    and can't reach this record (it is in the masked state), nor a lock they could release."""
    with open(_procs(slot.k), "a") as f:
        f.write(f"{pid} {procinfo.start_time(pid) or '-'}\n")


def _busy(k: int) -> bool:
    """Whether a CLI process recorded for slot ``k`` still runs, or can't be told: a record
    that can't be read, or a line that isn't one, keeps the slot taken (codex-1)."""
    try:
        lines = _procs(k).read_text().splitlines()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        return True
    for line in lines:
        pid, _, start = line.partition(" ")
        try:
            pid_n = int(pid)
        except ValueError:
            return True
        if procinfo.alive(pid_n):
            now = procinfo.start_time(pid_n)
            if start == "-" or now is None or now == start:  # unreadable: maybe the same (codex-2, t-80e0fb)
                return True
    return False


def _empty(path: str) -> bool:
    """Remove everything in slot ``path`` (read-only directories included), keeping ``path``;
    whether it is empty now (codex-2).  Never through a symlink: ``path`` must be this user's
    own directory, and each entry goes by ``remove``, which unlinks a symlink itself."""
    if not _own_dir(path):
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        names = os.listdir(fd)
        for name in names:
            remove(Path(path) / name)
        return not os.listdir(fd)
    except OSError:
        return False
    finally:
        os.close(fd)


def make_slots() -> None:
    """Make the pool's directories, if they aren't there yet.  Raises OSError if it can't."""
    os.makedirs(slot_top(), mode=0o700, exist_ok=True)
    if not _pool_ok():
        return
    for p in slot_paths():
        try:
            os.mkdir(p, 0o700)
        except FileExistsError:
            pass  # a symlink or a file there is never used (_own_dir)


def _slot_lock(k: int) -> int:
    locks = cfg.state_dir() / "read-slots"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    return os.open(locks / f"{k}.lock", os.O_RDONLY | os.O_CREAT, 0o600)


def take_slot(usable: Callable[[str], bool] | None = None) -> Slot | None:
    """A free, empty read slot (one ``usable`` accepts), held until ``give_slot`` and while a
    CLI recorded for it (``note_process``) runs; None when there is none.  A slot that isn't this
    user's own directory, or can't be emptied, is passed over.  Raises OSError if the pool can't
    be made."""
    make_slots()
    if not _pool_ok():
        return None
    for k, path in enumerate(slot_paths()):
        if usable is not None and not usable(path):
            continue
        fd = _slot_lock(k)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        procs = str(_procs(k))
        try:
            with _registering(procs):  # no command registers on it meanwhile (codex-3)
                if _busy(k) or not _empty(path):  # a dead worker's CLI still reads it, or leftovers
                    os.close(fd)
                    continue
                _procs(k).unlink(missing_ok=True)
                owner = _new_owner(procs)
        except OSError:
            os.close(fd)
            continue
        return Slot(path=path, fd=fd, k=k, owner=owner)
    return None


def give_slot(slot: Slot | None) -> None:
    """Empty ``slot`` and let it go (a slot that can't be emptied is passed over until a sweep
    or a later taker can)."""
    if slot is None:
        return
    try:
        # Under the registration lock, the allocation ended first: a command start still in flight
        # for it is then refused, or registered before and keeps the slot (codex-3, t-80e0fb).
        with _registering(str(_procs(slot.k))):
            if not _busy(slot.k):  # a command sandbox still reading it keeps it, for a sweep
                _new_owner(str(_procs(slot.k)))
                _empty(slot.path)
    except OSError:
        pass
    finally:
        release(slot.fd)


def publish(slot: Slot, name: str, src: str) -> str:
    """A read-only copy of directory ``src`` at ``<slot>/<name>``, complete or absent: written
    under a temporary name in the slot, which no other turn can read, then renamed.  Raises
    OSError if it can't be made."""
    dest = os.path.join(slot.path, name)
    tmp = os.path.join(slot.path, f".tmp-{uuid.uuid4().hex}")
    try:
        shutil.copytree(src, tmp, symlinks=True)
        _read_only(Path(tmp))
        os.rename(tmp, dest)
    except (OSError, shutil.Error) as e:
        remove(Path(tmp))
        raise OSError(f"the copy could not be made: {e}") from e
    return dest


def sweep_slots() -> None:
    """Empty every slot no job or CLI holds (a crashed worker's)."""
    if not _pool_ok():
        return
    for k, path in enumerate(slot_paths()):
        if not _own_dir(path):
            continue
        try:
            fd = _slot_lock(k)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The check and the emptying under the registration lock, with the old allocation
            # ended first: a command start still in flight for a crashed worker's job then either
            # registered before (the slot is busy and stays) or is refused (codex-3, t-6daba8).
            with _registering(str(_procs(k))):
                if not _busy(k):
                    _new_owner(str(_procs(k)))
                    _empty(path)
        except OSError:
            pass
        finally:
            os.close(fd)


def stale(bus, thread_id: str) -> bool:
    """A thread's snapshots are no longer needed: the thread is gone, or no job of it is
    queued or running.  A review waiting for the author's fix stays open (#143), maybe for
    good; its next pass makes the snapshot again (a new head needs a new one anyway)."""
    from .db import BusError
    try:
        bus.thread(thread_id)
    except BusError:
        return True
    return bus.active_job(thread_id) is None


def _use_lock(thread_id: str) -> int:
    locks = root() / ".locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    return os.open(locks / f"{thread_id}.use", os.O_RDWR | os.O_CREAT, 0o600)


def hold(thread_id: str, wait: float | None = None, cancelled: Callable[[], bool] | None = None) -> int | None:
    """Mark ``thread_id``'s snapshot in use until ``release`` (or until this process exits):
    no sweep removes it meanwhile (#164).  Shared, so it only waits for a sweep that is
    removing it right now, and like ``_locked`` for at most ``wait`` seconds (LOCK_WAIT_S)
    or until ``cancelled()``.  Returns the lock's descriptor, or None if it wasn't taken."""
    if not _ID.fullmatch(thread_id):
        return None
    try:
        fd = _use_lock(thread_id)
    except OSError:
        return None
    deadline = time.monotonic() + (LOCK_WAIT_S if wait is None else wait)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fd, held = None, fd
                return held
            except BlockingIOError:
                if time.monotonic() >= deadline or (cancelled is not None and cancelled()):
                    return None
                time.sleep(0.2)
            except OSError:
                return None
    finally:
        if fd is not None:  # not taken, or cancelled() raised: never left open
            os.close(fd)


def release(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def sweep(bus, only: str | None = None) -> None:
    """Remove the snapshots and writable copies of every thread that no longer needs them (or of
    ``only``), except one a worker holds; and, sweeping every thread, empty the read slots no job
    holds.  A change thread's recorded workspace (#17 stage 2) lives between jobs, so it is never
    removed here as an idle copy: it goes only once its thread is closed or gone
    (writable.sweep_workspaces), and no directory holding one is removed with a thread's copies."""
    from . import writable
    keep = [os.path.realpath(w) for w in writable.recorded_paths(bus)]
    dirs = [p for top in (root(), work_root()) if top.is_dir() for p in top.iterdir()]
    for p in dirs:
        if p.name.startswith(".") or (only is not None and p.name != only):
            continue
        real = os.path.realpath(p)
        if any(w == real or w.startswith(real + os.sep) for w in keep):
            continue
        with _locked(p.name, wait=0) as mine:  # the decision and the removal, together
            if not mine:  # a held lock: being built for a live job
                continue
            try:
                fd = _use_lock(p.name)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                continue  # a running job's turns read it
            try:
                if stale(bus, p.name) and not _commands_left(p):
                    remove(p)
            finally:
                os.close(fd)
    writable.sweep_workspaces(bus, only=only)
    if only is None:
        sweep_slots()


def _commands_left(thread_dir: Path) -> bool:
    """End the command grants beside this thread's writable copies (broker.py, ``<copy>.cmd``) as
    the worker would (``broker.reap``: revoked under the grant's lock, so no command starts after,
    and every recorded sandbox killed), and say whether one may still run: then the copies stay,
    for a later sweep (codex-3).  A grant that can't be ended, or a directory that can't be read,
    counts as one running."""
    from . import broker
    if not thread_dir.is_dir():
        return False
    try:
        grants = [e.path for e in os.scandir(thread_dir) if e.name.endswith(".cmd")]
    except OSError:
        return True
    return not all(broker.reap(os.path.join(g, broker.SPEC_NAME), wait_s=5) for g in grants)


# The most files a resumed follow-up lists as added to or removed from the copy (#126).
MAX_DELTA = 200


def delta(repo: str, old_head: str, snap: Snapshot, baseline: bool) -> tuple[list[str], list[str]] | None:
    """The files a full snapshot of ``snap.head`` has that one of ``old_head`` didn't, and the
    ones it lost (#126), for a resumed follow-up whose session was given the old head's whole
    list (``baseline``: see complete()); or None when that can't be told exactly enough, so
    the whole list is shown: no baseline, a sparse copy now, the old list too long to have
    been listed whole, a symlink changed or deleted, a type change, a git error, or over
    MAX_DELTA files."""
    if not baseline or snap.mode != "full" or not snap.path or not _ID.fullmatch(old_head):
        return None
    env = _git_env(repo)
    out = _git(repo, env, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--no-ext-diff",
               f"{old_head}^{{commit}}", f"{snap.head}^{{commit}}", "--") if env is not None else None
    if out is None:
        return None
    have = set(snap.files)
    recs = out.split(b"\0")
    added, removed = [], []
    # Records: ":oldmode newmode oldsha newsha status", then the path.
    for meta, path in zip(recs[0::2], recs[1::2]):
        fields = meta.split()
        if len(fields) != 5:
            return None
        old_mode, new_mode, status = fields[0].lstrip(b":"), fields[1], fields[4]
        name = os.fsdecode(path)
        if b"120000" in (old_mode, new_mode):
            # A symlink changed: whether it is in the copy can change too (codex-7); a deleted
            # one was in the old copy only if its target was in the tree then (#134); and an
            # added one can change where other, unchanged symlinks resolve.
            return None
        if status == b"A" and name in have:  # not a submodule, which the copy leaves out
            added.append(name)
        elif status == b"D" and _safe(name) and old_mode != b"160000":  # a submodule never was in it
            removed.append(name)
        elif status not in (b"A", b"D", b"M"):
            return None  # a type change, or anything else: can't tell (antigravity-5)
    if len(added) + len(removed) > MAX_DELTA:
        return None
    # The earlier prompt listed the old copy whole only if its list fit (see listing).
    esc = escaped  # as listing() shows them (antigravity-1)
    old = (have - set(added)) | set(removed)
    if len("\n".join(map(esc, old))) > MAX_LISTING:  # measured as listing() shows them
        return None
    return sorted(map(esc, added)), sorted(map(esc, removed))


def complete(snap: Snapshot) -> bool:
    """Whether a prompt listing ``snap`` lists every file of the head's tree: a full copy
    whose list fits MAX_LISTING (listing() shows it whole).  A baseline for delta()."""
    if not snap.path or snap.mode != "full":
        return False
    return len("\n".join(escaped(p) for p in snap.files)) <= MAX_LISTING


# How much of a snapshot's file list a prompt shows a peer that can't list directories.
MAX_LISTING = 12_000


def escaped(path: str) -> str:
    """``path`` as a prompt lists it: a non-UTF-8 byte and a control character escaped (a line
    feed as backslash-x0a), and a backslash doubled first, so a name with the literal text
    backslash-x0a is told apart from one with a line feed (#190)."""
    path = path.replace("\\", "\\\\").encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    return re.sub(r"[\x00-\x1f\x7f]", lambda m: f"\\x{ord(m.group()):02x}", path)


# Files a peer can't read as text, or that a tool writes, by the end of their name: listed after
# every other file when the list is cut (#466).
_LISTED_LAST = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp", ".ico", ".icns", ".tif", ".tiff", ".svg",
                ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".wav", ".ogg", ".webm", ".mov", ".pdf",
                ".zip", ".gz", ".xz", ".zst", ".tar", ".jar", ".so", ".dylib", ".dll", ".exe", ".wasm", ".bin", ".map",
                ".snap", ".pbxproj", ".xcscheme", ".xcworkspacedata", ".storyboard", ".min.js", ".min.css")


def _spread(files: list[str]) -> list[str]:
    """``files`` (sorted) in the order a cut list takes them (#466): one of each directory in turn,
    then a second of each, and so on, so no directory's files hide another's; _LISTED_LAST's only
    after all the others."""
    seen: dict[tuple[bool, str], int] = {}
    ranked = []
    for p in files:
        last = p.lower().endswith(_LISTED_LAST)
        turn = seen[last, _parent(p)] = seen.get((last, _parent(p)), 0) + 1
        ranked.append((last, turn, p))
    return [p for _, _, p in sorted(ranked)]


def listing(snap: Snapshot, limit: int = MAX_LISTING) -> str:
    """The snapshot's files, one per line, capped at ``limit`` characters.  When they don't
    all fit, the changed files' directories and the top level come first, then a few files of
    every other directory (``_spread``), then a count of files per directory, so a peer that
    can't list directories still sees the layout."""
    # A non-UTF-8 name (kept as surrogates for the filesystem) is shown escaped, and so is a line
    # break or other control character in one, so each name stays on its own line (#186, codex-1).
    files = [escaped(p) for p in snap.files]
    snap = Snapshot(head=snap.head, files=files, changed=[escaped(p) for p in snap.changed])
    text = "\n".join(files)
    if len(text) <= limit:
        return text
    dirs = {_parent(p) for p in snap.changed} | {""}
    first = [p for p in files if _parent(p) in dirs]
    rest = [p for p in files if _parent(p) not in dirs]
    counts: dict[str, int] = {}
    for p in files:
        d = _parent(p)
        if d:
            counts[d] = counts.get(d, 0) + 1
    summary = [f"{d}/ ({n} files)" for d, n in sorted(counts.items())]
    budget = limit // 2
    shown, used = [], 0
    for p in first + _spread(rest):
        if used + len(p) + 1 > budget:
            break
        shown.append(p)
        used += len(p) + 1
    kept = set(shown)
    out = "\n".join([p for p in first if p in kept] + [p for p in rest if p in kept])
    out += (f"\n[... {len(files) - len(shown)} more files not listed, from any of the directories below: "
            "the list above may show only some of a directory's files ...]")
    dir_text, used = [], 0
    for line in summary:
        if used + len(line) + 1 > limit - budget:
            dir_text.append(f"[... {len(summary) - len(dir_text)} more directories not listed ...]")
            break
        dir_text.append(line)
        used += len(line) + 1
    if dir_text:
        out += "\nDirectories, with the number of files directly in each:\n" + "\n".join(dir_text)
    return out


# ----------------------------------------------------------------- other repositories (#118)
#
# A review or discussion may name other allow-listed repositories its peers may read
# (``read_repos``), each pinned to one commit when the thread is requested.  Each gets a
# read-only copy of that commit's tree under the thread's snapshot directory:
#
#     <state>/snapshots/<thread id>/.read/<slot>-<commit id>/        the files, read-only
#     <state>/snapshots/<thread id>/.read/<slot>-<commit id>.json   what is in it
#
# A hidden name, so a head snapshot's build (which replaces every other head's copy) leaves it
# alone; it goes with the thread's directory when ``sweep`` removes that.  Its lifetime is the
# thread's: the worker holds the thread (``hold``) for any job whose turns read one, and only a
# sweep removes it.  Unlike a head's copy it holds no tool configuration (CONFIG_DIRS and
# CONFIG_FILES, at any depth, in any case), no symlinks and no submodules: a peer harness may
# load instructions, skills, agents, hooks or MCP servers from a directory it is given (Copilot
# CLI does from an added one), and a read repo is only something to read.

# Directories and file names that a peer harness (or an editor) reads as configuration.
CONFIG_DIRS = frozenset({".git", ".jj", ".github", ".githooks", ".copilot", ".claude", ".claude-plugin", ".codex",
                         ".gemini", ".antigravity", ".agents", ".agent", "_agents", "_agent", ".vscode", ".cursor"})
CONFIG_FILES = frozenset({".mcp.json", "agents.md", "agents.override.md", "claude.md", "claude.local.md",
                          "gemini.md"})
# Stored with a copy: one made under another exclusion list is made again.
READ_POLICY = 1
# The most read repos one thread may name.
MAX_READ_REPOS = 4


def tool_config(path: str) -> bool:
    """Whether ``path`` (relative, /-separated) is, or is inside, tool configuration."""
    parts = [p.lower() for p in path.split("/")]
    return any(p in CONFIG_DIRS for p in parts[:-1]) or parts[-1] in CONFIG_DIRS or parts[-1] in CONFIG_FILES


@dataclass
class ReadCopy:
    """A read repo's copy (``path``), or why there is none."""
    repo: str
    commit: str
    rev: str = ""
    path: str | None = None
    files: list[str] = field(default_factory=list)
    excluded: int = 0  # tool configuration files left out
    skipped: int = 0  # symlinks and submodules left out
    reason: str = ""
    mode: str = "failed"  # "full", "over_cap" or "failed"
    # Upstream sources only (#332): why each file not in the copy isn't, and the commit each
    # file pinned at a tag object's id was fetched at, both by its path in the copy.
    failed: dict[str, str] = field(default_factory=dict)
    resolved: dict[str, str] = field(default_factory=dict)


def resolve_rev(repo: str, rev: str | None) -> tuple[str, list[str]]:
    """``rev`` (None: the checked-out commit, jj's ``@`` or git's ``HEAD``) in ``repo`` as
    ("found", [full id]), ("ambiguous", ids), ("missing", []), ("unknown", []) or, when git
    would have to resolve it in what may be a partial clone, ("partial_clone", []).  In a jj
    repository a jj revision (read with --ignore-working-copy, so nothing is snapshotted),
    falling back to git in a colocated one; else a git revision.  Replacement objects ignored."""
    kind = cfg.vcs(repo)
    # Its messages in English, which "is ambiguous" is matched in (antigravity-3).
    c_env = {k: v for k, v in os.environ.items() if k != "LANGUAGE"} | {"LC_ALL": "C"}
    if kind == "jj":
        try:
            out = subprocess.run(["jj", "log", "--ignore-working-copy", "--no-graph", "--color=never", "-r",
                                  rev or "@", "-T", 'commit_id ++ "\\n"', "--limit", "2"],
                                 cwd=repo, env=c_env, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            out = None
        if out is not None and out.returncode == 0:
            ids = out.stdout.split()
            if len(ids) == 1 and re.fullmatch(r"[0-9a-f]{40,64}", ids[0]):
                return "found", ids
            if len(ids) > 1:
                return "ambiguous", ids
            return "missing", []
        # An ambiguous prefix (codex-4), not a missing rev whose name holds the words (codex-6).
        if out is not None and "is ambiguous" in out.stderr and "doesn't exist" not in out.stderr:
            return "ambiguous", []
        if rev is None or not os.path.exists(os.path.join(repo, ".git")):
            return ("missing" if out is not None else "unknown"), []
    env = _git_env(repo)
    if env is None:
        return "unknown", []
    if partial_clone(repo):
        # Resolving a rev may fetch a missing object, and a git older than 2.44 ignores
        # GIT_NO_LAZY_FETCH (codex-1): never in a partial clone.
        return "partial_clone", []
    try:
        # Not --quiet: git says on stderr when a prefix or a ref name is ambiguous, and still
        # picks a ref by precedence (codex-4).  Never a lazy fetch (codex-1).
        # Ambiguous ref names warned of whatever the config says (antigravity-3).
        out = subprocess.run(["git", "-c", "core.warnAmbiguousRefs=true", "rev-parse", "--verify", "--end-of-options",
                              f"{rev or 'HEAD'}^{{commit}}"], cwd=repo,
                             env={k: v for k, v in env.items() if k != "LANGUAGE"} | {"GIT_NO_LAZY_FETCH": "1",
                                                                                      "LC_ALL": "C"},
                             capture_output=True, text=True,
                             timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", []
    commit = out.stdout.strip()
    if "is ambiguous" in out.stderr:
        return "ambiguous", [commit] if commit else []
    if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", commit):
        return "found", [commit]
    return "missing", []


def ensure_read(repo: str, thread_id: str, slot: int, commit: str, max_bytes: int, rev: str = "",
                cancelled: Callable[[], bool] | None = None) -> ReadCopy:
    """The copy of read repo ``repo`` at ``commit`` for ``thread_id`` (its ``slot``-th read
    repo), made now or reused.  Never raises for a repository problem: one without a path
    says why there is none.  The caller holds the thread (``hold``) while its turns read it."""
    copy = ReadCopy(repo=repo, commit=commit, rev=rev)
    if not (_ID.fullmatch(commit) and _ID.fullmatch(thread_id)) or not isinstance(slot, int) or slot < 0:
        copy.reason = "the commit or thread id can't name a directory"
        return copy
    if max_bytes <= 0:
        copy.mode, copy.reason = "over_cap", "snapshots are turned off (max_snapshot_bytes is 0)"
        return copy
    with _locked(thread_id, cancelled=cancelled) as mine:
        if not mine:
            copy.reason = ("the job was cancelled" if cancelled is not None and cancelled()
                           else "another worker is still writing it")
            return copy
        rdir = root() / thread_id / ".read"
        rdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The exclusion policy is in the name: a copy made under another one is another copy.
        name = f"{slot}-{commit}-p{READ_POLICY}"
        final, meta = rdir / name, rdir / f"{name}.json"
        if final.is_dir():
            # Never removed or rebuilt here, only by a sweep once no job runs on the thread: another
            # worker's turn may still read it (antigravity-1).
            try:
                data = json.loads(meta.read_text())
                kept = ReadCopy(repo=repo, commit=commit, rev=rev, path=str(final), mode="full", files=data["files"],
                                excluded=data["excluded"], skipped=data["skipped"])
                fits = data["commit"] == commit and data["bytes"] <= max_bytes
            except (OSError, ValueError, KeyError, TypeError):
                copy.reason = "an earlier copy of it can't be read (it is made again once no job runs on the thread)"
                return copy
            if not fits:  # made under a larger cap than this worker's (codex-2)
                copy.mode, copy.reason = "over_cap", "its copy is over agent-bus's snapshot size cap"
                return copy
            return kept
        meta.unlink(missing_ok=True)
        for p in rdir.iterdir():
            if p.name.startswith(".tmp-"):
                remove(p)
        env = _git_env(repo)
        # A partial clone's missing objects would be fetched from its remote, with the repo's
        # own transport settings, outside any peer's sandbox (codex-1): no copy of one.
        if env is not None and partial_clone(repo):
            copy.reason = "it may be a partial clone, whose missing files git would fetch"
            return copy
        env = env and {**env, "GIT_NO_LAZY_FETCH": "1"}
        entries = _tree(repo, env, commit) if env is not None else None
        if entries is None:
            copy.reason = "git could not read the commit's tree"
            return copy
        blobs = [e for e in entries if e.kind == "blob" and e.mode != "120000" and _safe(e.path)]
        chosen = [e for e in blobs if not tool_config(e.path)]
        copy.excluded = len(blobs) - len(chosen)
        copy.skipped = sum(1 for e in entries if e.kind == "commit" or e.mode == "120000")
        if len(chosen) > MAX_FILES or sum(e.size for e in chosen) > max_bytes:
            copy.mode = "over_cap"
            copy.reason = f"its tree ({len(chosen)} files) is over agent-bus's snapshot size cap"
            return copy
        tmp = rdir / f".tmp-{uuid.uuid4().hex}"
        try:
            _write(repo, env, tmp, chosen)
            copy.files = sorted(e.path for e in chosen)
            _read_only(tmp)
            part = rdir / f".tmp-{uuid.uuid4().hex}.json"
            part.write_text(json.dumps({"commit": commit, "policy": READ_POLICY, "files": copy.files,
                                        "excluded": copy.excluded, "skipped": copy.skipped,
                                        "bytes": sum(e.size for e in chosen)}))
            os.replace(part, meta)
            os.rename(tmp, final)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            remove(tmp)
            copy.files, copy.reason = [], f"the copy could not be written: {e}"
            return copy
        copy.path, copy.mode = str(final), "full"
        return copy
