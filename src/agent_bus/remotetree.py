"""The copy of a review's pinned head that goes to a reviewer on another machine (#18 stage 2;
agreed on agent-bus thread t-d9e1d6, P2).

The machine that owns a review holds the repository; the reviewer's machine (the runner) holds
none of it and reads none of its own.  So the owner sends the head's files down the pipe, and
the runner writes them under its private scratch directory as ``head/``:

- **Owner** (``export``): from its own read-only snapshot of the head (``snapshot.ensure``), every
  regular file except tool configuration (``left_out``: ``snapshot.tool_config``, at any depth
  and in any case, also under a name a filesystem would fold into one), symlinks and submodules,
  as read repos' copies leave them out (#118).  The whole tree or nothing: a tree over the cap,
  or a name that can't be sent, is ``Unsendable`` and the pass is refused.
- **Runner** (``Receiver``): takes nothing on trust.  Each path is checked again (relative, no
  ``.`` or ``..``, no tool configuration, bounded), the files arrive in sorted order (so none
  twice), each is created new (``O_EXCL | O_NOFOLLOW``) with no execute bit, and its length and
  SHA-256 must match what was declared.  At the end the file count, byte count and the tree's
  digest must match the manifest, and the digest is computed again from what is on disk
  (``digest``) before the directory is used.  Nothing in it is ever run.

A review that names read repos or upstream files (#432, t-c454df P3) sends a second such tree,
``reads/`` beside ``head/``, made by the owner from its own read-only copies (``export_reads``)
and taken by the runner under the same checks and caps of its own, plus ``ReadsLayout``:

    reads/r<i>/<path>    the review's i-th read repo at its pinned commit
    reads/u/<i>/<path>   its i-th upstream source file

Numbered, so no path of the owner's crosses, and no repository name (``someorg/.github``) is
taken for tool configuration.

Both sides run on Linux and macOS: nothing here is Linux-only.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import shutil
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import snapshot, upstream

# The most a tree may hold, whatever either machine's ``max_snapshot_bytes`` says.
MAX_BYTES = 256 * 1024 * 1024
MAX_FILES = snapshot.MAX_FILES
# A file's bytes per frame, before base64 (a third more on the wire).
CHUNK = 192 * 1024
# One ``file`` or ``chunk`` frame's line: the chunk in base64, the path and the JSON around them.
MAX_FRAME = 512 * 1024
MAX_PATH = 4096
MAX_NAME = 255
MAX_DEPTH = 64
NAME = "head"
READS = "reads"
# The permissions of a received tree: nothing in it can be written or run.
DIR_MODE, FILE_MODE = 0o555, 0o444
_DIGEST = re.compile(r"[0-9a-f]{64}")


class Unsendable(Exception):
    """The owner can't send this tree whole: why, in its own words."""


class Refused(Exception):
    """The runner won't take what arrived as the tree: why."""


def _fold(name: str) -> str:
    """``name`` as a case- or normalization-insensitive filesystem might match it: compatibility
    normalized, case-folded, and without format characters (a zero-width joiner in ``.claude``,
    which some filesystems ignore in a lookup)."""
    out = unicodedata.normalize("NFKC", name).casefold()
    return "".join(c for c in out if unicodedata.category(c) != "Cf")


def left_out(path: str) -> bool:
    """Whether ``path`` (relative, /-separated) is tool configuration, which never crosses to
    another machine: as written, or as a filesystem that folds names would resolve it."""
    return snapshot.tool_config(path) or snapshot.tool_config("/".join(_fold(p) for p in path.split("/")))


def path_ok(path: object) -> bool:
    """Whether ``path`` may name a file of the tree: a relative, /-separated path, valid UTF-8,
    bounded in length and depth, with no NUL and no empty, ``.`` or ``..`` component, so it
    names one place under the tree's top however it is resolved."""
    if not isinstance(path, str) or not path or path.startswith("/"):
        return False
    try:
        raw = path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    parts = path.split("/")
    if len(raw) > MAX_PATH or len(parts) > MAX_DEPTH or "\0" in path:
        return False
    return all(p not in ("", ".", "..") and len(p.encode("utf-8")) <= MAX_NAME for p in parts)


def _line(path: str, size: int, sha: str) -> bytes:
    return path.encode("utf-8") + b"\0" + str(size).encode() + b"\0" + sha.encode() + b"\n"


@dataclass
class File:
    path: str      # relative to the tree
    source: str    # where the owner reads it
    size: int
    sha256: str


@dataclass
class Tree:
    """What the owner sends: the files, sorted by their paths' UTF-8 bytes, and their digest."""
    head: str
    files: list[File] = field(default_factory=list)
    bytes: int = 0
    digest: str = ""
    excluded: int = 0  # tool configuration files left out
    skipped: int = 0   # symlinks and submodules left out

    def manifest(self) -> dict:
        return {"digest": self.digest, "files": len(self.files), "bytes": self.bytes}


def _collect(tree: Tree, entries, cap: int, what: str) -> list[str]:
    """Add ``entries`` ((path to send, path judged as tool configuration, where the owner reads
    it), ...) to ``tree``: every regular file but tool configuration.  Returns the paths added.
    Unsendable, naming ``what``, for a name that can't be sent, a file that can't be read, or a
    tree over ``cap`` or MAX_FILES."""
    added = []
    for rel, own, source in entries:
        try:
            rel.encode("utf-8")
        except UnicodeEncodeError:
            raise Unsendable(f"a file name in {what} isn't valid UTF-8, which can't be sent") from None
        if left_out(own):
            tree.excluded += 1
            continue
        if not path_ok(rel):
            raise Unsendable(f"a file path in {what} is too long or too deep to send")
        try:
            st = os.lstat(source)
            if not stat.S_ISREG(st.st_mode):  # a symlink (the snapshot keeps those inside the tree)
                tree.skipped += 1
                continue
            size, sha = _hash(source)
        except OSError as e:
            raise Unsendable(f"this machine's copy of {what} couldn't be read ({type(e).__name__})") from None
        tree.files.append(File(rel, source, size, sha))
        added.append(rel)
        tree.bytes += size
        if tree.bytes > cap or len(tree.files) > MAX_FILES:
            raise Unsendable(f"{what}: over the size a remote review may send ({cap // (1024 * 1024)} MiB, "
                             f"{MAX_FILES} files)")
    return added


def _seal(tree: Tree) -> Tree:
    tree.files.sort(key=lambda f: f.path.encode("utf-8"))
    h = hashlib.sha256()
    for f in tree.files:
        h.update(_line(f.path, f.size, f.sha256))
    tree.digest = h.hexdigest()
    return tree


@dataclass
class Input:
    """One entry of a ``reads/`` tree: a read repo (``r<i>``) or an upstream file (``u/<i>``), its
    files as paths relative to ``top``, where the owner reads them.  ``export_reads`` fills in
    what is sent of it: ``sent``, relative to it, and how many files were left out."""
    name: str
    top: str
    files: list[str]
    sent: list[str] = field(default_factory=list)
    excluded: int = 0
    skipped: int = 0


def export_reads(inputs: list[Input], max_bytes: int, head: str = "") -> Tree:
    """The ``reads/`` tree of ``inputs``, the owner's own copies of a review's read repos and
    upstream files (whichever it could make: none gives an empty tree).  Whole or Unsendable, as
    ``export``, within the same cap for all of them together."""
    tree, cap = Tree(head=head), min(max_bytes, MAX_BYTES)
    for i in inputs:
        before = tree.excluded, tree.skipped
        sent = _collect(tree, ((f"{i.name}/{rel}", rel, os.path.join(i.top, rel)) for rel in i.files), cap,
                        "the read repos and upstream files")
        i.sent = sorted(p[len(i.name) + 1:] for p in sent)
        i.excluded, i.skipped = tree.excluded - before[0], tree.skipped - before[1]
    return _seal(tree)


class ReadsLayout:
    """The runner's own check of each file of a ``reads/`` tree as it arrives (``Receiver``'s
    ``check``): it is in one of the places the owner may fill, and the upstream files keep the
    caps they were fetched under (one file each, ``upstream``'s sizes)."""

    def __init__(self) -> None:
        self.upstream: set[str] = set()
        self.bytes = 0

    def __call__(self, path: str, size: int) -> None:
        parts = path.split("/")
        if parts[0] in {f"r{i}" for i in range(snapshot.MAX_READ_REPOS)} and len(parts) > 1:
            return
        if parts[0] != "u" or len(parts) < 3 or parts[1] not in {str(i) for i in range(upstream.MAX_SOURCES)}:
            raise Refused("a file outside the places of read repos and upstream files")
        if parts[1] in self.upstream:
            raise Refused("two files for one upstream source")
        self.upstream.add(parts[1])
        self.bytes += size
        if size > upstream.MAX_FILE_BYTES or self.bytes > upstream.MAX_TOTAL_BYTES:
            raise Refused("upstream files over their size limit")


def export(snap: snapshot.Snapshot, max_bytes: int) -> Tree:
    """The tree to send for ``snap``, the owner's own snapshot of the head.  Unsendable when the
    snapshot isn't the head's whole tree, is over ``max_bytes`` (or MAX_BYTES, or MAX_FILES)
    once the left-out files are gone, or holds a name that can't be sent."""
    if not snap.path or snap.mode != "full":
        raise Unsendable(snap.reason or "this machine has no complete copy of the head's tree"
                         if snap.mode != "sparse" else
                         "the head's tree is over this machine's snapshot size cap (max_snapshot_bytes)")
    tree = Tree(head=snap.head, skipped=snap.skipped)
    _collect(tree, ((rel, rel, os.path.join(snap.path, rel)) for rel in snap.files), min(max_bytes, MAX_BYTES),
             "the head's tree")
    return _seal(tree)


def _hash(path: str) -> tuple[int, str]:
    h, size = hashlib.sha256(), 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def frames(tree: Tree):
    """The frames that carry ``tree``'s files, in order: a ``file`` frame per file (with its
    first chunk), then ``chunk`` frames for the rest of a long one, and ``tree_end``.  OSError
    when a file can't be read; a file that changed since ``export`` is sent as it is now, and
    the runner's checks refuse it."""
    for f in tree.files:
        fd = os.open(f.source, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as src:
            data = src.read(CHUNK)
            yield {"type": "file", "path": f.path, "size": f.size, "sha256": f.sha256,
                   "data": base64.b64encode(data).decode("ascii")}
            sent = len(data)
            while sent < f.size:
                data = src.read(CHUNK)
                if not data:
                    break
                sent += len(data)
                yield {"type": "chunk", "data": base64.b64encode(data).decode("ascii")}
    yield {"type": "tree_end"}


def manifest_ok(m: object, max_bytes: int, max_files: int = MAX_FILES) -> bool:
    """Whether ``m`` is a manifest this machine can take: exactly a digest, a file count and a
    byte count, within its caps."""
    return (isinstance(m, dict) and set(m) == {"digest", "files", "bytes"}
            and isinstance(m["digest"], str) and _DIGEST.fullmatch(m["digest"]) is not None
            and type(m["files"]) is int and 0 <= m["files"] <= max_files
            and type(m["bytes"]) is int and 0 <= m["bytes"] <= max_bytes)


class Receiver:
    """The runner's side of an upload: frames in, files under ``stage`` (a new, private
    directory), or Refused.  ``done`` once ``tree_end`` arrived and everything matched."""

    def __init__(self, stage: Path, manifest: dict, check: Callable[[str, int], None] | None = None):
        """``check``: called with each file's path and size, once they are known to be safe, and
        may refuse it (``ReadsLayout``)."""
        self.stage, self.want, self.check = stage, manifest, check
        self.files = self.bytes = 0
        self.hash = hashlib.sha256()
        self.last: bytes | None = None
        self.done = False
        # The file being written: (descriptor, path, size, declared sha256, hasher, written).
        self._fd: int | None = None
        self._path = ""
        self._size = self._written = 0
        self._sha = ""
        self._hasher = hashlib.sha256()

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def frame(self, frame: object) -> None:
        if self.done:
            raise Refused("a frame after the end of the tree")
        kind = frame.get("type") if isinstance(frame, dict) else None
        if kind == "file":
            self._file(frame)
        elif kind == "chunk":
            if self._fd is None or set(frame) != {"type", "data"}:
                raise Refused("a chunk with no file open")
            self._write(frame["data"])
        elif kind == "tree_end":
            if set(frame) != {"type"} or self._fd is not None:
                raise Refused("the tree ended in the middle of a file")
            self._finish()
        else:
            raise Refused("a frame that isn't part of a tree")

    def _file(self, frame: dict) -> None:
        if self._fd is not None:
            raise Refused("a file began before the one before it was complete")
        if set(frame) != {"type", "path", "size", "sha256", "data"}:
            raise Refused("a file frame with missing or unknown fields")
        path, size, sha = frame["path"], frame["size"], frame["sha256"]
        if not path_ok(path):
            raise Refused("an unsafe file path")
        if left_out(path):
            raise Refused("a tool configuration file, which is never taken")
        raw = path.encode("utf-8")
        if self.last is not None and raw <= self.last:
            raise Refused("files out of order, or one sent twice")
        self.last = raw
        if type(size) is not int or size < 0 or not isinstance(sha, str) or not _DIGEST.fullmatch(sha):
            raise Refused("a file with no usable size or checksum")
        if self.files + 1 > self.want["files"] or self.bytes + size > self.want["bytes"]:
            raise Refused("more files or bytes than the manifest said")
        if self.check is not None:
            self.check(path, size)
        target = self.stage / path
        try:
            # Nothing but this receiver writes under ``stage``, and it makes no links: a parent
            # that exists is a directory it made, or a file it wrote (then this fails).
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except OSError as e:
            raise Refused(f"a path that collides with another on this machine's filesystem "
                          f"({type(e).__name__})") from None
        self._path, self._size, self._sha, self._written = path, size, sha, 0
        self._hasher = hashlib.sha256()
        self.files += 1
        self._write(frame["data"])

    def _write(self, data: object) -> None:
        if not isinstance(data, str):
            raise Refused("a chunk that isn't text")
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise Refused("a chunk that isn't base64") from None
        if len(raw) > CHUNK or self._written + len(raw) > self._size:
            raise Refused("a chunk over the size limit, or past its file's length")
        if not raw and self._size:
            raise Refused("an empty chunk")
        try:
            view = memoryview(raw)
            while view:
                view = view[os.write(self._fd, view):]
        except OSError as e:
            raise Refused(f"it couldn't be written ({type(e).__name__})") from None
        self._hasher.update(raw)
        self._written += len(raw)
        self.bytes += len(raw)
        if self._written == self._size:
            if self._hasher.hexdigest() != self._sha:
                raise Refused("a file whose contents don't match its checksum")
            try:
                os.fchmod(self._fd, FILE_MODE)  # never executable, whatever it was at the head
            except OSError as e:
                raise Refused(f"it couldn't be written ({type(e).__name__})") from None
            self.close()
            self.hash.update(_line(self._path, self._size, self._sha))

    def _finish(self) -> None:
        if (self.files != self.want["files"] or self.bytes != self.want["bytes"]
                or self.hash.hexdigest() != self.want["digest"]):
            raise Refused("a tree that doesn't match its manifest")
        try:
            for d, _, _ in list(os.walk(self.stage)):
                os.chmod(d, DIR_MODE)
        except OSError as e:
            raise Refused(f"it couldn't be made read-only ({type(e).__name__})") from None
        # And as the filesystem now has it: one that folded two names into one, or changed a
        # name, holds another tree than the one that was sent.
        if digest(self.stage) != (self.want["digest"], self.want["files"], self.want["bytes"]):
            raise Refused("a tree this machine's filesystem doesn't hold as it was sent")
        self.done = True


def digest(top: Path | str, max_bytes: int = MAX_BYTES, max_files: int = MAX_FILES) -> tuple[str, int, int] | None:
    """(digest, files, bytes) of the tree at ``top`` as it is on disk now, or None when it isn't
    one this module wrote and left whole: missing, holding anything but directories and regular
    files, a path ``path_ok`` or ``left_out`` wouldn't pass, over the caps, or with any
    permission other than the ones it is given (directories 0555, files 0444: one that became
    writable or executable, or that ``remove`` had begun on, isn't reused; codex-6)."""
    try:
        st = os.lstat(top)
        if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != DIR_MODE:
            return None
        found: list[str] = []
        stack = [""]
        while stack:
            rel = stack.pop()
            with os.scandir(os.path.join(top, rel) if rel else top) as it:
                for e in it:
                    sub = f"{rel}/{e.name}" if rel else e.name
                    if e.is_symlink():
                        return None
                    mode = stat.S_IMODE(e.stat(follow_symlinks=False).st_mode)
                    if e.is_dir(follow_symlinks=False):
                        if mode != DIR_MODE:
                            return None
                        stack.append(sub)
                    elif e.is_file(follow_symlinks=False):
                        if mode != FILE_MODE or not path_ok(sub) or left_out(sub) or len(found) >= max_files:
                            return None
                        found.append(sub)
                    else:
                        return None
        h, total = hashlib.sha256(), 0
        for rel in sorted(found, key=lambda p: p.encode("utf-8")):
            size, sha = _hash(os.path.join(top, rel))
            total += size
            if total > max_bytes:
                return None
            h.update(_line(rel, size, sha))
        return h.hexdigest(), len(found), total
    except (OSError, UnicodeError):
        return None


def remove(path: Path | str) -> None:
    """Remove a tree this module wrote (its directories are read-only), or whatever else is at
    ``path``; a symlink there is unlinked, never followed.  Best effort."""
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            os.unlink(path)
            return
    except OSError:
        return
    try:
        for d, _, _ in os.walk(path):
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
    finally:
        shutil.rmtree(path, ignore_errors=True)
