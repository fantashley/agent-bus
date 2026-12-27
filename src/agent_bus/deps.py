"""A repo's installed dependencies, for reviewers that run commands (#445, design t-4a3c70 P6).

A review turn that may run commands works in a copy of the pinned head, which has no ignored files:
no ``node_modules``.  A ``repos`` entry's ``review_deps`` names such directories of the checkout,
each with the lockfile that governs it.  For each one that matches the head's lockfile
(``_installed``), ``publish`` puts a filtered copy in the job's read slot, which both sandboxes already
show that job read-only and hide from every other:

    <state>-read/<k>/d/<dir>/     the copied files, read-only, at their paths in the checkout

and ``link_into`` gives each turn's writable copy of the head a real directory ``<dir>`` whose
entries are links into the slot.  So a tool can write its cache there (``node_modules/.cache``) and
no package can be changed; Node resolves a package's own requires from where it really lies, the
slot; a link to a workspace package goes to the head's own code in the copy; and rg, grep -r and find,
which don't follow links, don't search the dependencies unless asked to.

What is copied is code nobody here reviewed.  It never leaves the sandboxes, brings no new mount,
mask or grant, and anything that goes wrong leaves it out, with the reason in the prompt: never the
turn's commands, nor the pass.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import snapshot

# What one job copies at most, over all its directories: files, links and directories, and bytes.
MAX_ENTRIES = 100_000
MAX_BYTES = 1024 * 1024 * 1024
MAX_LOCK_BYTES = 64 * 1024 * 1024
# The slot's directory for them, beside r<i>/ (read repos) and u/ (upstream files).
SLOT_NAME = "d"

# Left out by name, in any case, wherever they are: where credentials usually are.  Names can't
# prove that a tree holds none.
SECRET_NAMES = (".env", ".env.*", ".npmrc", ".yarnrc", ".yarnrc.yml", ".netrc", "_netrc", ".pypirc",
                ".git-credentials", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "*.p12", "*.pfx")
# Left out when they hold a private key: certificates and test data have these names too.
KEY_NAMES = ("*.pem", "*.key")
KEY_BYTES = 1024 * 1024
# Left out at a directory's top: caches, which a tool then makes in the writable copy.
CACHES = frozenset({".cache", ".vite", ".turbo"})


class Skip(Exception):
    """Why a directory isn't given, for the prompt and the event."""


@dataclass
class Deps:
    """One ``review_deps`` entry in this job: its copy in the read slot, or why there is none."""
    dir: str
    lockfile: str
    path: str | None = None
    # Whether an install record says that what is installed is what the head's lockfile says.
    checked: bool = False
    files: int = 0
    left_out: int = 0      # files and directories that may hold secrets, or tool configuration
    links_out: int = 0     # links that led out of the copied directories and the head
    workspace: list[tuple[str, str]] = field(default_factory=list)  # (link in dir, path in the head)
    reason: str = ""


# ---------------------------------------------------------------- does the install match the head?


def _read(top: str, rel: str, what: str) -> bytes:
    """The regular file ``rel`` of ``top``, reached through no symlink."""
    path = os.path.join(top, rel)
    if os.path.realpath(path) != path:
        raise Skip(f"{what} isn't there" if not os.path.lexists(path) else f"{what} is behind a symlink")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_LOCK_BYTES:
                raise Skip(f"{what} isn't a regular file of at most {MAX_LOCK_BYTES >> 20} MiB")
            return f.read()
    except FileNotFoundError:
        raise Skip(f"{what} isn't there") from None
    except OSError as e:
        raise Skip(f"{what} can't be read ({e.strerror})") from e


def _name(text: str) -> str:
    """A name out of a lockfile or a tree, for a one-line reason."""
    text = snapshot.escaped(text)
    return text if len(text) <= 100 else text[:100] + "..."


def _packages(text: bytes, what: str) -> dict[str, dict]:
    """The installed packages of an npm lockfile (``packages``, npm 7 and later), workspaces' own
    nested ones included: not the root's or a workspace's entry, whose version is the repo's."""
    try:
        packages = json.loads(text)["packages"]
        out = {k: v for k, v in packages.items() if "node_modules" in k.split("/")}
        if all(isinstance(v, dict) for v in out.values()):
            return out
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    raise Skip(f"{what} has no list of packages agent-bus can read (npm 7 or later writes one)")


def npm_mismatch(head: bytes, record: bytes, lockfile: str) -> str | None:
    """How what npm installed (``node_modules/.package-lock.json``) differs from the head's
    lockfile, or None.  A package the lockfile marks optional may be missing: npm skips one for
    another platform."""
    want, have = _packages(head, f"the head's {lockfile}"), _packages(record, "npm's install record")

    def same(a: dict, b: dict) -> bool:
        if bool(a.get("link")) != bool(b.get("link")) or a.get("version") != b.get("version"):
            return False
        key = "integrity" if a.get("integrity") and b.get("integrity") else "resolved"
        return a.get(key) == b.get(key)

    differs = sorted(k for k, v in have.items() if k not in want or not same(want[k], v))
    missing = sorted(k for k, v in want.items()
                     if k not in have and not (v.get("optional") or v.get("devOptional")))
    if not (differs or missing):
        return None
    first = (differs or missing)[0]
    return (f"what is installed isn't what the head's {lockfile} says: {len(differs)} packages differ and "
            f"{len(missing)} are missing, e.g. {_name(first)}")


def _installed(lockfile: str, head: bytes, checkout: str) -> tuple[bool, bytes]:
    """(whether an install record shows that the head's lockfile ``head`` is what is installed in
    ``checkout``, the bytes that showed it, to be read again once the copy is made).  By the
    lockfile's name: npm's and pnpm's installs leave a record, which must agree.  For any other
    the checkout's own lockfile must be the head's, which says nothing about what is installed."""
    where, name = os.path.split(lockfile)
    if name in ("package-lock.json", "npm-shrinkwrap.json"):
        record = _read(checkout, os.path.join(where, "node_modules", ".package-lock.json"), "npm's install record")
        why = npm_mismatch(head, record, lockfile)
        if why:
            raise Skip(why)
        return True, record
    if name == "pnpm-lock.yaml":
        record = _read(checkout, os.path.join(where, "node_modules", ".pnpm", "lock.yaml"), "pnpm's install record")
        if record.replace(b"\r\n", b"\n").strip() != head.replace(b"\r\n", b"\n").strip():
            raise Skip(f"what is installed isn't what the head's {lockfile} says (pnpm's install record differs)")
        return True, record
    own = _read(checkout, lockfile, f"the checkout's {lockfile}")
    if own != head:
        raise Skip(f"the checkout's {lockfile} isn't the head's")
    return False, own


# ---------------------------------------------------------------- the copy


class _Copy:
    """Copies directories of ``checkout`` under ``top``, within the job's caps, and never through
    a symlink; the links themselves are noted, and made once every directory is there."""

    def __init__(self, checkout: str, top: str, cancelled: Callable[[], bool]):
        self.checkout, self.top, self.cancelled = checkout, top, cancelled
        self.entries = self.bytes = 0

    def tree(self, d: Deps) -> list[str]:
        """Copy ``d``'s directory; its symlinks, by their paths in the checkout."""
        links: list[str] = []
        os.makedirs(os.path.join(self.top, d.dir), mode=0o700)
        todo = [d.dir]
        while todo:
            here = todo.pop()
            with os.scandir(os.path.join(self.checkout, here)) as it:
                found = sorted(it, key=lambda e: e.name)
            for e in found:
                self._count()
                rel = f"{here}/{e.name}"
                if (_named(e.name, SECRET_NAMES) or snapshot.tool_config(e.name)
                        or (here == d.dir and e.name.lower() in CACHES)):
                    d.left_out += e.name.lower() not in CACHES
                elif e.is_symlink():
                    links.append(rel)
                elif e.is_dir(follow_symlinks=False):
                    os.mkdir(os.path.join(self.top, rel), 0o700)
                    todo.append(rel)
                elif not e.is_file(follow_symlinks=False) or not self._file(rel, e.name):
                    d.left_out += 1
                else:
                    d.files += 1
        return links

    def _count(self) -> None:
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise Skip(f"the installed dependencies are over agent-bus's cap of {MAX_ENTRIES:,} files")
        if self.entries % 500 == 0 and self.cancelled():
            raise Skip("the job was cancelled")

    def _file(self, rel: str, name: str) -> bool:
        """Copy one file's bytes (never a hard link: pnpm's files are its store's); False for one
        that isn't a regular file, or holds a private key."""
        with os.fdopen(os.open(os.path.join(self.checkout, rel), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),
                       "rb") as src:
            st = os.fstat(src.fileno())
            if not stat.S_ISREG(st.st_mode):
                return False
            if _named(name, KEY_NAMES):
                if b"PRIVATE KEY" in src.read(KEY_BYTES):
                    return False
                src.seek(0)
            self.bytes += st.st_size
            if self.bytes > MAX_BYTES:
                raise Skip(f"the installed dependencies are over agent-bus's cap of {MAX_BYTES >> 20:,} MiB")
            fd = os.open(os.path.join(self.top, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as dst:
                _bytes(src, dst, st.st_size)
                os.fchmod(dst.fileno(), 0o555 if st.st_mode & 0o100 else 0o444)
        return True

    def link(self, d: Deps, rel: str, given: list[Deps], head: str) -> None:
        """Make the copy of link ``rel``, by where it really leads: a relative link to a file that was
        copied; for a top-level link (or one in an @scope or .bin) to a path the head has, one for
        ``link_into`` to make in each turn's copy; otherwise none."""
        target = os.path.relpath(os.path.realpath(os.path.join(self.checkout, rel)), self.checkout)
        if any(_within(target, g.dir) for g in given):
            if os.path.lexists(os.path.join(self.top, target)):
                os.symlink(os.path.relpath(target, os.path.dirname(rel)), os.path.join(self.top, rel))
            else:
                d.links_out += 1
            return
        inner = os.path.relpath(rel, d.dir)
        top, _, rest = inner.partition("/")
        if target.split("/")[0] in ("..", ".") or (rest and ("/" in rest or not _opened(top))) \
                or not os.path.exists(os.path.join(head, target)):
            d.links_out += 1
        else:
            d.workspace.append((inner, target))


def _bytes(src, dst, size: int) -> None:
    """``size`` bytes of ``src``, shared with it where the filesystem can (a reflink)."""
    left = size
    try:
        while left > 0:
            n = os.copy_file_range(src.fileno(), dst.fileno(), left)
            if n == 0:
                break
            left -= n
    except (AttributeError, OSError):  # macOS has none; another filesystem, or an old kernel
        pass
    if left:
        src.seek(size - left)
        dst.seek(size - left)
        shutil.copyfileobj(src, dst)


def _named(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name.lower(), p) for p in patterns)


def _within(path: str, top: str) -> bool:
    return path == top or path.startswith(top + "/")


def _opened(name: str) -> bool:
    """Whether a top-level entry is a real directory of links in each turn's copy, not one link:
    those that may hold a link to a workspace package."""
    return name.startswith("@") or name == ".bin"


def _source(checkout: str, head: str, d: Deps, masked: list[str]) -> None:
    """Raises Skip unless ``d.dir`` is a directory of the checkout's own that may be shown, and
    that the head leaves free."""
    real = os.path.join(checkout, d.dir)
    if not os.path.isdir(real):
        raise Skip("the checkout has no such directory")
    if os.path.realpath(real) != real:
        raise Skip("it is behind a symlink")
    if any(_within(real, m) or _within(m, real) for m in masked):
        raise Skip("it is in, or holds, a path commands can't read")
    if os.path.lexists(os.path.join(head, d.dir)):
        raise Skip("the head has files of its own there")
    parent = os.path.dirname(os.path.join(head, d.dir))
    if not os.path.isdir(parent) or os.path.realpath(parent) != parent:
        raise Skip("the head has no directory for it")


def publish(slot: snapshot.Slot, repo: str, head: str, wanted: list[dict], masked: list[str],
            cancelled: Callable[[], bool] = lambda: False) -> list[Deps]:
    """The dependencies ``wanted`` (``Config.review_deps``) of the checkout ``repo``, copied into
    ``slot`` for the head whose full snapshot is at ``head``: one ``Deps`` each, with the reason for
    one that isn't there.  A directory that can't be given doesn't keep the others out."""
    checkout, head = os.path.realpath(repo), os.path.realpath(head)
    top = os.path.join(slot.path, SLOT_NAME)
    out = [Deps(dir=w["dir"], lockfile=w["lockfile"]) for w in wanted]
    copy = _Copy(checkout, top, cancelled)
    records: dict[str, tuple[bytes, bool, bytes]] = {}
    links: dict[str, list[str]] = {}

    def drop(d: Deps, why: str) -> None:
        d.reason, d.path = why, None
        if not snapshot.remove(Path(top, d.dir)):
            raise OSError(f"{os.path.join(top, d.dir)} could not be removed")

    for d in out:
        try:
            _source(checkout, head, d, masked)
            if d.lockfile not in records:
                lock = _read(head, d.lockfile, f"the head's {d.lockfile}")
                records[d.lockfile] = (lock, *_installed(d.lockfile, lock, checkout))
            d.checked = records[d.lockfile][1]
            before = copy.entries, copy.bytes
            try:
                links[d.dir] = copy.tree(d)
            except (Skip, OSError):
                copy.entries, copy.bytes = before  # it goes again, and leaves the others their room
                raise
            d.path = os.path.join(top, d.dir)
        except Skip as e:
            drop(d, str(e))
        except OSError as e:
            drop(d, f"it could not be copied ({e.strerror or e})")
    for d in out:  # an install that ran meanwhile may have left a mix of both
        if d.path:
            try:
                if _installed(d.lockfile, records[d.lockfile][0], checkout)[1] != records[d.lockfile][2]:
                    raise Skip("")
            except Skip:
                drop(d, "it changed while agent-bus copied it")
    given = [d for d in out if d.path]
    for d in given:
        for rel in links[d.dir]:
            copy.link(d, rel, given, head)
    for d in given:
        snapshot._read_only(Path(d.path))
    return out


def link_into(copy: str, given: list[Deps]) -> None:
    """Give a turn's writable copy of the head the directories in ``given``: each a real directory of
    links to its entries in the slot, and to the head's own code for the workspace packages.  Raises
    OSError if it can't."""
    for d in given:
        if not d.path:
            continue
        here = os.path.join(copy, d.dir)
        os.mkdir(here, 0o700)
        for name in os.listdir(d.path):
            src = os.path.join(d.path, name)
            if _opened(name) and os.path.isdir(src) and not os.path.islink(src):
                os.mkdir(os.path.join(here, name), 0o700)
                for sub in os.listdir(src):
                    os.symlink(os.path.join(src, sub), os.path.join(here, name, sub))
            else:
                os.symlink(src, os.path.join(here, name))
        for inner, target in d.workspace:
            link = os.path.join(here, inner)
            os.symlink(os.path.relpath(os.path.join(copy, target), os.path.dirname(link)), link)
