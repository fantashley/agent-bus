"""A repo's installed dependencies, for reviewers that run commands (#445, design t-4a3c70 P6).

A review turn that may run commands works in a copy of the pinned head, which has no ignored files:
no ``node_modules``.  A ``repos`` entry's ``review_deps`` names such directories of the checkout,
each with the lockfile that governs it.  For each one that matches the head's lockfile
(``_installed``, ``npm_tree``), ``publish`` puts a filtered copy in the job's read slot, which both
sandboxes already show that job read-only and hide from every other, once the whole of it is made and
checked in agent-bus's state, which no command can read:

    <state>-read/<k>/d/<dir>/     the copied files, read-only, at their paths in the checkout

and ``link_into`` gives each turn's writable copy of the head a real directory ``<dir>`` whose
entries are links into the slot.  So a tool can write its cache there (``node_modules/.cache``) and
no package can be changed; Node resolves a package's own requires from where it really lies, the
slot (so one that requires a workspace package doesn't find it: the prompt says so).  Of pnpm's store
(``node_modules/.pnpm``), only the packages that the named directories lead to are copied, at their
own places in the slot (#469, design t-37af46 P2).  A link to a workspace package goes to the head's own code in the copy; and rg, grep -r and find, which don't
follow links, don't search the dependencies unless asked to.

What is copied is code nobody here reviewed.  It never leaves the sandboxes, brings no new mount,
mask or grant, and anything that goes wrong leaves it out, with the reason in the prompt: never the
turn's commands, nor the pass.
"""

from __future__ import annotations

import errno
import fnmatch
import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import config as cfg
from . import snapshot

# What one job copies at most, over all its directories, unless the config says otherwise: files,
# links and directories, and bytes.
MAX_ENTRIES = cfg.DEFAULTS["max_review_deps_files"]
MAX_BYTES = cfg.DEFAULTS["max_review_deps_bytes"]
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
# Left out at a directory's top: caches, which a tool then makes in the writable copy.  Vite writes
# its bundled config to .vite-temp and leaves the directory behind: as a link to the read-only copy,
# it kept Vitest from starting (#468).  By name, not every dot directory: some are part of the
# install (.bin, .pnpm, npm's .store, Prisma's generated .prisma).
CACHES = frozenset({".cache", ".vite", ".vite-temp", ".turbo"})


CHANGED = "it changed while agent-bus copied it"
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Skip(Exception):
    """Why a directory isn't given, for the prompt and the event."""


@dataclass
class Deps:
    """One ``review_deps`` entry in this job: its copy in the read slot, or why there is none."""
    dir: str
    lockfile: str
    path: str | None = None
    # What was compared with the head's lockfile: "npm" (npm's record, and each package's own
    # version), "pnpm" (pnpm's record alone) or "" (nothing that is installed).
    checked: str = ""
    files: int = 0
    left_out: int = 0      # files and directories that may hold secrets, or tool configuration
    links_out: int = 0     # links that led out of the copied directories and the head
    store: str = ""        # pnpm's store beside the lockfile, by its path in the checkout
    reach: set[str] = field(default_factory=set)  # the directories of it that this one's links lead to
    workspace: list[tuple[str, str]] = field(default_factory=list)  # (link in dir, path in the head)
    # The packages the head's lockfile lists that aren't installed (#493), by their path in the
    # checkout: all of them, those outside ``dir`` too.
    missing: tuple[str, ...] = ()
    reason: str = ""


# ---------------------------------------------------------------- does the install match the head?


def _open(top: str, rel: str, flags: int) -> int:
    """Open ``rel`` of the directory ``top`` with ``flags``, one component at a time, so none of
    them can be a symlink, or become one meanwhile (codex-1 on PR #456)."""
    fd = os.open(top, _DIR)
    *above, last = rel.split("/")
    try:
        for part in above:
            fd, old = os.open(part, _DIR, dir_fd=fd), fd
            os.close(old)
        return os.open(last, flags, dir_fd=fd)
    finally:
        os.close(fd)


def _read(top: str, rel: str, what: str) -> bytes:
    """The regular file ``rel`` of ``top``, reached through no symlink."""
    try:
        with os.fdopen(_open(top, rel, _FILE), "rb") as f:
            data = f.read(MAX_LOCK_BYTES + 1) if stat.S_ISREG(os.fstat(f.fileno()).st_mode) else None
    except FileNotFoundError:
        raise Skip(f"{what} isn't there") from None
    except OSError as e:
        raise Skip(f"{what} is behind a symlink" if e.errno in (errno.ELOOP, errno.ENOTDIR)
                   else f"{what} can't be read ({e.strerror})") from e
    if data is None or len(data) > MAX_LOCK_BYTES:
        raise Skip(f"{what} isn't a regular file of at most {MAX_LOCK_BYTES >> 20} MiB")
    return data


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


# How many packages may be missing from an install that otherwise matches the head (#493).
MAX_MISSING = 20


def npm_mismatch(head: bytes, record: bytes, lockfile: str) -> tuple[str | None, tuple[str, ...]]:
    """(How what npm installed (``node_modules/.package-lock.json``) differs from the head's
    lockfile, or None; the packages that are missing when that is all, at most MAX_MISSING, #493:
    the rest can be used, where ``stand_in`` finds no other in a missing one's place.)  A package the lockfile marks optional may be missing: npm skips one for
    another platform.  One that came inside another's tarball (``inBundle``) may be in the record
    alone: npm's lockfile often names only the package that brought it, whose integrity covers it (#471)."""
    want, have = _packages(head, f"the head's {lockfile}"), _packages(record, "npm's install record")

    def same(a: dict, b: dict) -> bool:
        if bool(a.get("link")) != bool(b.get("link")) or a.get("version") != b.get("version"):
            return False
        key = "integrity" if a.get("integrity") or b.get("integrity") else "resolved"
        return a.get(key) == b.get(key)

    def bundled(k: str) -> bool:
        # Up to the package whose tarball it came in.  npm sets inBundle by who depends on it, also on
        # one it had to fetch because the tarball lacked it: that one has a source of its own (codex-1
        # on PR #473).
        while (v := have.get(k, {})).get("inBundle"):
            k, inside, _ = k.rpartition("/node_modules/")
            if not inside or v.get("resolved") or v.get("integrity"):
                return False
        by = want.get(k, {})
        return bool(k in have and by.get("bundleDependencies") and by.get("integrity") and same(by, have[k]))

    differs = sorted(k for k, v in have.items()
                     if not (same(want[k], v) if k in want else v.get("inBundle") and bundled(k)))
    missing = sorted(k for k, v in want.items() if k not in have and not v.get("optional"))

    if not differs and len(missing) <= MAX_MISSING and all(
            _plain(k) and "node_modules" in k.split("/")[:-1] for k in missing):
        return None, tuple(missing)
    first = (differs or missing)[0]
    return (f"what is installed isn't what the head's {lockfile} says: {len(differs)} packages differ and "
            f"{len(missing)} are missing, e.g. {_name(first)}"), ()


def _plain(path: str) -> bool:
    """Whether a package's path in a lockfile is one below the lockfile: no "..", empty or absolute part."""
    return all(part not in ("", ".", "..") for part in path.split("/")) and "\0" not in path


def _there(root: str, rel: str) -> bool:
    """Whether ``root`` has ``rel``, looked up only inside it: a directory of the head may be a link
    out of it, and the path comes from the head's lockfile (codex-4 on PR #497)."""
    if not _plain(rel):
        return False
    parent = os.path.realpath(os.path.join(root, os.path.dirname(rel)))
    return _within(parent, os.path.realpath(root)) and os.path.lexists(os.path.join(root, rel))


def _place(path: str) -> tuple[str, str]:
    """(what has the ``node_modules`` a package's ``path`` is in, or ""; ``node_modules/<name>``)."""
    parts = path.split("/")
    at = len(parts) - 2 - parts[-2::-1].index("node_modules")  # the last one before the package's name
    return "/".join(parts[:at]), "/".join(parts[at:])


def stand_in(path: str, there: Callable[[str], bool]) -> str | None:
    """The package code would silently get in the place of the missing one at ``path``, or None: Node
    takes one of the same name from any node_modules further up.  ``there``: whether a reviewer's copy
    of the head will have that path, from whichever directory or lockfile (codex-2 on PR #497)."""
    above, name = _place(path)
    while above:
        above = above.rpartition("/")[0]
        other = f"{above}/{name}" if above else name
        if there(other):
            return other
    return None


def npm_tree(top: str, d: Deps, record: bytes, checkout: str, links: list[str]) -> None:
    """Raises Skip unless the packages in ``d``'s copy under ``top`` are the ones npm's ``record``
    lists there, each at its version by its own package.json, and of the ``links`` in ``checkout``
    those that stand for a package (a workspace's) are the ones it lists, each to its target: npm leaves an old record behind when an
    install is interrupted, and itself takes one only while no package differs from it (codex-3 on
    PR #456)."""
    where = os.path.dirname(d.lockfile)
    listed = {os.path.join(where, k): v for k, v in _packages(record, "npm's install record").items()}
    found, places, todo = set(), set(), [d.dir]
    while todo:
        here = todo.pop()
        places.add(here)
        names = os.listdir(os.path.join(top, here)) if os.path.isdir(os.path.join(top, here)) else []
        for name in names:
            rel = f"{here}/{name}"
            if name.startswith(".") or not os.path.isdir(os.path.join(top, rel)):
                continue
            if name.startswith("@") and os.path.basename(here) == "node_modules":
                todo.append(rel)
                continue
            found.add(rel)
            todo.append(f"{rel}/node_modules")
    want = {k: v for k, v in listed.items() if _within(k, d.dir) and not v.get("link")}
    wrong = sorted(found ^ set(want))
    for rel in sorted(found & set(want)):
        try:
            version = json.loads(Path(top, rel, "package.json").read_bytes()).get("version")
        except (OSError, ValueError, AttributeError, RecursionError):
            version = None
        if str(version or "").strip().lstrip("v=") != str(want[rel].get("version") or "").strip().lstrip("v="):
            wrong.append(rel)
    linked = {rel for rel in links if os.path.dirname(rel) in places and not os.path.basename(rel).startswith(".")}
    for rel in sorted(linked | {k for k, v in listed.items() if _within(k, d.dir) and v.get("link")}):
        entry = listed.get(rel, {})
        if rel not in linked or not entry.get("link") or os.path.realpath(os.path.join(checkout, rel)) \
                != os.path.realpath(os.path.join(checkout, where, str(entry.get("resolved")))):
            wrong.append(rel)
    if wrong:
        raise Skip(f"npm's install record isn't what is installed: {len(wrong)} packages are missing, unlisted, or at "
                   f"another version or target, e.g. {_name(wrong[0])}")


# The lockfiles whose installs leave a record (``_installed``).
RECORDED = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml")


def _installed(lockfile: str, head: bytes, checkout: str) -> tuple[str, bytes, tuple[str, ...]]:
    """(which install record shows that the head's lockfile ``head`` is what was installed in
    ``checkout``, as ``Deps.checked``; the bytes that showed it, to be read again once the copy is
    made; the packages that are missing, ``npm_mismatch``'s).  By the lockfile's name: npm's and pnpm's installs leave a record, which must agree.  For any other
    the checkout's own lockfile must be the head's, which says nothing about what is installed."""
    where, name = os.path.split(lockfile)
    if name in ("package-lock.json", "npm-shrinkwrap.json"):
        record = _read(checkout, os.path.join(where, "node_modules", ".package-lock.json"), "npm's install record")
        why, missing = npm_mismatch(head, record, lockfile)
        if why:
            raise Skip(why)
        return "npm", record, missing
    if name == "pnpm-lock.yaml":
        record = _read(checkout, os.path.join(where, "node_modules", ".pnpm", "lock.yaml"), "pnpm's install record")
        if record.replace(b"\r\n", b"\n").strip() != head.replace(b"\r\n", b"\n").strip():
            raise Skip(f"what is installed isn't what the head's {lockfile} says (pnpm's install record differs)")
        return "pnpm", record, ()
    own = _read(checkout, lockfile, f"the checkout's {lockfile}")
    if own != head:
        raise Skip(f"the checkout's {lockfile} isn't the head's")
    return "", own, ()


# ---------------------------------------------------------------- the copy


@dataclass
class _Tree:
    """What was copied of one directory: a named one, or a package's in a pnpm store."""
    links: list[str] = field(default_factory=list)  # its symlinks, by their paths in the checkout
    files: int = 0
    left_out: int = 0


class _Copy:
    """Copies directories of ``checkout`` under ``top``, within the job's caps, and never through
    a symlink (each is opened by ``_open``); the links themselves are noted, and made once every
    directory is there."""

    def __init__(self, checkout: str, top: str, cancelled: Callable[[], bool], max_entries: int | None = None,
                 max_bytes: int | None = None):
        self.checkout, self.top, self.cancelled = checkout, top, cancelled
        self.max_entries = MAX_ENTRIES if max_entries is None else max_entries
        self.max_bytes = MAX_BYTES if max_bytes is None else max_bytes
        self.entries = self.bytes = 0
        self.seen: dict[str, tuple] = {}  # each directory copied, as it was when it was read
        self.stored: dict[str, _Tree] = {}  # each package's directory of a pnpm store copied
        # Where each link led when it was followed: what is checked and made is that, not where it
        # leads by then (codex-3 on PR #474).
        self.targets: dict[str, str] = {}

    def tree(self, d: Deps) -> _Tree:
        """Copy ``d``'s directory, and what it leads to in pnpm's store.  If that fails, what it added
        is gone again, and the others have their room."""
        if any(_within(d.dir, s) for s in self.stored):
            raise Skip("it is in pnpm's own store: name the directory whose links lead there")
        before, stored = (self.entries, self.bytes), set(self.stored)
        try:
            own = self._tree(d, d.dir)
            todo = [self._in_store(d, rel) for rel in own.links]
            while todo:
                there = todo.pop()
                if there is None or there in d.reach:
                    continue
                if there not in self.stored:
                    if os.path.lexists(os.path.join(self.top, there)):
                        raise Skip("a directory named before it, with another lockfile, holds pnpm's store")
                    self.stored[there] = _Tree()  # so that a failure in it removes it
                    self.stored[there] = self._tree(d, there)
                d.reach.add(there)
                todo += [self._in_store(d, rel) for rel in self.stored[there].links]
            return own
        except (Skip, OSError):
            self.entries, self.bytes = before
            self.forget(d, set(self.stored) - stored)
            raise

    def _in_store(self, d: Deps, rel: str) -> str | None:
        """The directory of ``d``'s pnpm store that link ``rel`` leads into (``.pnpm/foo@1.0.0``).
        Never ``.pnpm/node_modules``, whose links lead to nearly all of it (``hoisted``)."""
        target = self.targets[rel]
        if not d.store or not target.startswith(d.store + "/"):
            return None
        name = target[len(d.store) + 1:].split("/")[0]
        there = f"{d.store}/{name}"
        if name == "node_modules" or _hidden(name):
            return None
        # One that was copied and is gone since still counts, for ``unchanged`` to see (codex-2 on PR #474).
        return there if there in self.stored or os.path.isdir(os.path.join(self.checkout, there)) else None

    def _target(self, rel: str) -> str:
        """Where the link ``rel`` really leads, from the checkout's root."""
        return os.path.relpath(os.path.realpath(os.path.join(self.checkout, rel)), self.checkout)

    def forget(self, d: Deps, stored: set[str]) -> None:
        """Remove what ``tree`` copied for ``d`` alone: its directory, and ``stored`` of the pnpm
        stores.  Never the other packages of a store that lies in it (codex-1 on PR #474).  The
        directories above them stay, if empty: they may be another's (antigravity-2)."""
        for s in stored:
            self.stored.pop(s, None)
        for rel in [d.dir, *stored]:
            self._remove(rel)

    def _remove(self, rel: str) -> None:
        """Remove ``rel`` from the copy, but for the packages in ``stored``."""
        path = os.path.join(self.top, rel)
        if rel in self.stored or not os.path.lexists(path):
            return
        if any(_within(s, rel) for s in self.stored):
            for name in os.listdir(path):
                self._remove(f"{rel}/{name}")
        elif os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif not snapshot.remove(Path(path)):
            raise OSError(f"{path} could not be removed")

    def hoisted(self, store: str) -> None:
        """Make the links of ``store``'s own ``node_modules`` that lead to packages which are copied:
        Node finds there what a package uses without declaring it.  The rest aren't followed, or
        nearly the whole store would come along (t-37af46).  None at all where they don't fit."""
        top = f"{store}/node_modules"
        made: list[tuple[str, str]] = []
        todo = [top]
        while todo:
            here = todo.pop()
            try:
                fd = _open(self.checkout, here, _DIR)
            except OSError:
                continue
            try:
                with os.scandir(fd) as it:
                    for e in it:
                        rel = f"{here}/{e.name}"
                        if e.is_symlink() and not _hidden(e.name):
                            target = self._target(rel)
                            if "/".join(target.split("/")[:store.count("/") + 2]) in self.stored \
                                    and os.path.lexists(os.path.join(self.top, target)):
                                made.append((rel, target))
                        elif here == top and e.name.startswith("@") and e.is_dir(follow_symlinks=False):
                            todo.append(rel)
            finally:
                os.close(fd)
        size = len(made) + len({top, *(os.path.dirname(rel) for rel, _ in made)})
        if not made or self.entries + size > self.max_entries or os.path.lexists(os.path.join(self.top, top)):
            return
        self.entries += size
        for rel, target in made:
            self._symlink(rel, target)

    def _symlink(self, rel: str, target: str) -> None:
        os.makedirs(os.path.dirname(os.path.join(self.top, rel)), mode=0o700, exist_ok=True)
        os.symlink(os.path.relpath(target, os.path.dirname(rel)), os.path.join(self.top, rel))

    def _tree(self, d: Deps, top: str) -> _Tree:
        """Copy the directory ``top`` for ``d``, but for a pnpm store in it."""
        out = _Tree()
        rel = top
        while rel and not os.path.lexists(os.path.join(self.top, rel)):  # it, and those above it that are new
            self._count()
            rel = os.path.dirname(rel)
        os.makedirs(os.path.join(self.top, top), mode=0o700, exist_ok=True)
        todo = [top]
        while todo:
            here = todo.pop()
            fd = _open(self.checkout, here, _DIR)
            try:
                self.seen[here] = _state(fd)
                with os.scandir(fd) as it:
                    for e in it:
                        rel = f"{here}/{e.name}"
                        if d.store and rel == d.store:
                            continue
                        self._count()
                        if _hidden(e.name) or (here == d.dir and e.name.lower() in CACHES):
                            out.left_out += e.name.lower() not in CACHES
                        elif e.is_symlink():
                            out.links.append(rel)
                            self.targets[rel] = self._target(rel)
                        elif e.is_dir(follow_symlinks=False):
                            os.mkdir(os.path.join(self.top, rel), 0o700)
                            todo.append(rel)
                        elif not e.is_file(follow_symlinks=False) or not self._file(fd, rel, e.name):
                            out.left_out += 1
                        else:
                            out.files += 1
            finally:
                os.close(fd)
        return out

    def unchanged(self, d: Deps, own: _Tree) -> None:
        """Raises Skip if anything was added to, removed from or renamed in ``d``'s directories, or
        in those of pnpm's store it leads to, since they were read, or a link of theirs leads elsewhere
        (a file that changed as it was read is ``_file``'s to notice)."""
        depth = d.store.count("/") + 2
        for here, was in self.seen.items():
            if "/".join(here.split("/")[:depth]) in d.reach if d.store and _within(here, d.store) \
                    else _within(here, d.dir):
                try:
                    fd = _open(self.checkout, here, _DIR)
                except OSError:
                    raise Skip(CHANGED) from None
                try:
                    if _state(fd) != was:
                        raise Skip(CHANGED)
                finally:
                    os.close(fd)
        for links in (own.links, *(self.stored[s].links for s in d.reach)):
            if any(self._target(rel) != self.targets[rel] for rel in links):
                raise Skip(CHANGED)

    def _count(self) -> None:
        self.entries += 1
        if self.entries > self.max_entries:
            raise Skip(f"the installed dependencies are over agent-bus's cap of {self.max_entries:,} files, with those "
                       "named before it: the user can name fewer directories or raise max_review_deps_files")
        if self.entries % 500 == 0 and self.cancelled():
            raise Skip("the job was cancelled")

    def _file(self, at: int, rel: str, name: str) -> bool:
        """Copy the bytes of file ``name`` in the open directory ``at`` (never a hard link: pnpm's
        files are its store's); False for one that isn't a regular file, or holds a private key."""
        with os.fdopen(os.open(name, _FILE, dir_fd=at), "rb") as src:
            st = os.fstat(src.fileno())
            if not stat.S_ISREG(st.st_mode):
                return False
            if _named(name, KEY_NAMES):
                if b"PRIVATE KEY" in src.read(KEY_BYTES):
                    return False
                src.seek(0)
            self.bytes += st.st_size
            if self.bytes > self.max_bytes:
                raise Skip(f"the installed dependencies are over agent-bus's cap of {self.max_bytes >> 20:,} MiB, with "
                           "those named before it: the user can name fewer directories or raise max_review_deps_bytes")
            fd = os.open(os.path.join(self.top, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as dst:
                _bytes(src, dst, st.st_size)
                os.fchmod(dst.fileno(), 0o555 if st.st_mode & 0o100 else 0o444)
            if _state(src.fileno()) != _state_of(st):
                raise Skip(CHANGED)
        return True

    def link(self, d: Deps, rel: str, given: list[Deps], head: str) -> None:
        """Make the copy of link ``rel``, by where it really leads: a relative link to a file that was
        copied, in a given directory or pnpm's store; for a top-level link (or one in an @scope or .bin) to a path the head has, one for
        ``link_into`` to make in each turn's copy; otherwise none."""
        target = self.targets[rel]
        if any(_within(target, g.dir) or (g.store and _within(target, g.store)) for g in given):
            if os.path.lexists(os.path.join(self.top, target)):
                self._symlink(rel, target)
            else:
                d.links_out += 1
            return
        if d.store and _within(rel, d.store):  # a package's own link: the slot has nothing for it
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
    """``size`` bytes of ``src`` and no more, shared with it where the filesystem can (a reflink)."""
    left = size
    try:
        while left > 0:
            n = os.copy_file_range(src.fileno(), dst.fileno(), left)
            if n == 0:
                break
            left -= n
    except (AttributeError, OSError):  # macOS has none; another filesystem, or an old kernel
        pass
    src.seek(size - left)
    dst.seek(size - left)
    while left > 0:
        chunk = src.read(min(left, 1 << 20))
        if not chunk:
            break  # it shrank: ``_file`` sees that it changed
        dst.write(chunk)
        left -= len(chunk)


def _state(fd: int) -> tuple:
    return _state_of(os.fstat(fd))


def _state_of(st: os.stat_result) -> tuple:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _hidden(name: str) -> bool:
    """Whether a file or directory of this name is never shown: a credential's, or tool
    configuration's."""
    return _named(name, SECRET_NAMES) or snapshot.tool_config(name)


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
    if any(_hidden(part) for part in d.dir.split("/")):
        raise Skip("its name is one of those agent-bus never shows (credentials or tool configuration)")
    if os.path.basename(d.lockfile) in RECORDED and os.path.basename(d.dir) != "node_modules":
        raise Skip(f"{os.path.basename(d.lockfile)} says only what is in a node_modules")
    if os.path.basename(d.lockfile) in RECORDED and not _within(d.dir, os.path.dirname(d.lockfile) or d.dir):
        raise Skip(f"{d.lockfile} isn't the lockfile of a directory outside its own")
    real = os.path.join(checkout, d.dir)
    if not os.path.isdir(real):
        raise Skip("the checkout has no such directory")
    if os.path.realpath(real) != real:
        raise Skip("it is behind a symlink")
    if any(_within(real, m) or _within(m, real) for m in masked):
        raise Skip("it is in, or holds, a path commands can't read")
    if os.path.lexists(os.path.join(head, d.dir)):
        raise Skip("the head has files of its own there")
    if os.path.basename(d.lockfile) == "pnpm-lock.yaml":
        d.store = os.path.join(os.path.dirname(d.lockfile), "node_modules", ".pnpm")
        store = os.path.join(checkout, d.store)
        if _within(d.dir, d.store):
            raise Skip("it is in pnpm's own store: name the directory whose links lead there")
        if os.path.realpath(store) != store:
            raise Skip("pnpm's store is behind a symlink")
        if any(_within(store, m) or _within(m, store) for m in masked):
            raise Skip("pnpm's store is in, or holds, a path commands can't read")
    parent = os.path.dirname(os.path.join(head, d.dir))
    if not os.path.isdir(parent) or os.path.realpath(parent) != parent:
        raise Skip("the head has no directory for it")


def publish(slot: snapshot.Slot, stage: Path, repo: str, head: str, wanted: list[dict], masked: list[str],
            cancelled: Callable[[], bool] = lambda: False, max_entries: int | None = None,
            max_bytes: int | None = None) -> list[Deps]:
    """The dependencies ``wanted`` (``Config.review_deps``) of the checkout ``repo``, copied into
    ``slot`` for the head whose full snapshot is at ``head``: one ``Deps`` each, with the reason for
    one that isn't there.  A directory that can't be given doesn't keep the others out.  Everything is
    copied and checked at ``stage`` (new, in agent-bus's state), and goes into the slot whole or, on an
    OSError, not at all (codex-2 on PR #456)."""
    try:
        stage.mkdir(parents=True, mode=0o700)
        out = _collect(repo, head, wanted, masked, _Copy(os.path.realpath(repo), str(stage), cancelled, max_entries,
                                                         max_bytes))
        given = [d for d in out if d.path]
        if given:
            dest = os.path.join(slot.path, SLOT_NAME)
            try:
                os.rename(stage, dest)
                snapshot._read_only(Path(dest))  # after: a read-only directory can't be moved
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                snapshot.publish(slot, SLOT_NAME, str(stage))  # the state is a mount of its own
            for d in given:
                d.path = os.path.join(dest, d.dir)
        return out
    finally:
        snapshot.remove(stage)


def _collect(repo: str, head: str, wanted: list[dict], masked: list[str], copy: _Copy) -> list[Deps]:
    """``publish``'s copies, made by ``copy`` at its ``top``."""
    top, checkout, head = copy.top, os.path.realpath(repo), os.path.realpath(head)
    out = [Deps(dir=w["dir"], lockfile=w["lockfile"]) for w in wanted]
    records: dict[str, tuple[bytes, str, bytes, tuple[str, ...]]] = {}
    trees: dict[str, _Tree] = {}

    for d in out:
        try:
            _source(checkout, head, d, masked)
            if d.lockfile not in records:
                lock = _read(head, d.lockfile, f"the head's {d.lockfile}")
                records[d.lockfile] = (lock, *_installed(d.lockfile, lock, checkout))
            d.checked = records[d.lockfile][1]
            d.missing = tuple(os.path.join(os.path.dirname(d.lockfile), k) for k in records[d.lockfile][3])
            trees[d.dir] = copy.tree(d)
            d.path = os.path.join(top, d.dir)
        except Skip as e:  # nothing of it is there: ``tree`` leaves nothing when it fails
            d.reason = str(e)
        except OSError as e:
            d.reason = f"it could not be copied ({e.strerror or e})"

    def refuse(d: Deps, why: str) -> None:
        d.reason, d.path = why, None
        copy.forget(d, d.reach - {s for o in out if o.path for s in o.reach})

    for d in out:  # an install that ran meanwhile may have left a mix of both
        if d.path:
            try:
                if _installed(d.lockfile, records[d.lockfile][0], checkout)[1] != records[d.lockfile][2]:
                    raise Skip(CHANGED)
                copy.unchanged(d, trees[d.dir])
                if d.checked == "npm":
                    npm_tree(top, d, records[d.lockfile][2], checkout, trees[d.dir].links)
            except Skip as e:
                refuse(d, str(e))

    def has(o: Deps, rel: str) -> bool:
        return bool(o.path) and _within(rel, o.dir) and (_there(top, rel) or rel in trees[o.dir].links)

    def holder(rel: str) -> Deps | None:
        return next((o for o in out if has(o, rel)), None)

    def stood_in() -> list[tuple[Deps, str, str, str]]:
        """(The directory to leave out, the missing package, what stands in for it, the lockfile) for
        each missing package that something in a reviewer's copy would load another one for."""
        found = []
        for d in out:
            for path in d.missing if d.path else ():
                by = _place(path)[0]
                user = holder(by) if "node_modules" in by.split("/") else None
                if "node_modules" in by.split("/") and user is None and not _there(head, by):
                    continue  # it belonged to a package that is missing itself: nobody loads it
                other = stand_in(path, lambda rel: _there(head, rel) or holder(rel) is not None)
                if other is None:
                    continue
                had = holder(other)
                # The one with the package that would load it; for the head's own code, the one it would
                # get it from, if that is this install's, else the one that lacks it.
                found.append((user or (had if had and had.lockfile == d.lockfile else None)
                              or next((o for o in out if o.path and _within(path, o.dir)), d), path, other, d.lockfile))
        return found

    # Only once it is settled what else isn't given, and one at a time from the top down, as what
    # stands in is always further up: a directory that isn't given keeps no other out, whatever
    # their order (antigravity-1 and codex-5 on PR #497).
    while found := stood_in():
        d, path, other, lockfile = min(found, key=lambda f: (f[0].dir.count("/"), f[0].dir, f[1]))
        refuse(d, f"{_name(path)}, which the head's {lockfile} lists, isn't installed, and code would get "
                  f"{_name(other)} in its place")
    given = [d for d in out if d.path]
    told: set[str] = set()
    for d in given:  # what a package shared by several holds is told with the first that is given
        for tree in (trees[d.dir], *(copy.stored[there] for there in sorted(d.reach - told))):
            d.files += tree.files
            d.left_out += tree.left_out
            for rel in tree.links:
                copy.link(d, rel, given, head)
        told |= d.reach
    for store in sorted({d.store for d in given if d.reach}):
        copy.hoisted(store)
    return out


def link_into(copy: str, given: list[Deps]) -> None:
    """Give a turn's writable copy of the head the directories in ``given``: each a real directory of
    links to its entries in the slot, and to the head's own code for the workspace packages.  Raises
    OSError if it can't, with none of them left there."""
    made: list[str] = []
    try:
        _link_into(copy, given, made)
    except OSError:
        for here in made:
            snapshot.remove(Path(here))
        raise


def _link_into(copy: str, given: list[Deps], made: list[str]) -> None:
    for d in given:
        if not d.path:
            continue
        here = os.path.join(copy, d.dir)
        os.mkdir(here, 0o700)
        made.append(here)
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
