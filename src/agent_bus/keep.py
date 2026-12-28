"""A reviewer's own small files, kept from one pass of a review to its next (#445, design t-4a3c70 P6).

Each turn that may run commands works in a new copy of the head, removed when it ends, so a reviewer
wrote its reproduction scripts again on every pass.  What it leaves in ``NAME`` in its copy is now
copied out once the turn's CLI and every command it started are gone, and copied into the same
reviewer's next copy:

    <state>/kept/<bus>/<thread>/<participant>/files/   the files
    <state>/kept/<bus>/<thread>/<participant>/head     the head they were written against

That is in agent-bus's state, which no command can read, and nothing is mounted or granted for it.
Commands also ran the reviewed head's code, which can write there too, so the files are only data to
agent-bus (regular files and directories, within the caps, never a link followed), go to no other
participant and no other thread, and the prompt says where they are from.  They go once the thread
is closed (``sweep``).
"""

from __future__ import annotations

import hashlib
import os
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import config as cfg
from . import snapshot

NAME = ".agent-bus-keep"
MAX_FILES = 64
MAX_BYTES = 1024 * 1024


class NotKept(Exception):
    """Why a turn's files weren't kept."""


@dataclass
class Kept:
    files: int = 0
    head: str = ""
    why: str = ""  # why what the last turn left there wasn't kept, if it wasn't


def top() -> Path:
    """Per bus database, like the snapshots."""
    return cfg.state_dir() / "kept" / snapshot.root().name


def _where(thread_id: str, agent: str) -> Path:
    # A participant's name by its digest: it names a directory whatever is in it.
    return top() / thread_id / hashlib.sha256(agent.encode()).hexdigest()[:16]


def kept(thread_id: str, agent: str) -> Kept:
    """What ``agent`` has from its earlier passes on the thread."""
    here = _where(thread_id, agent)
    out = Kept()
    try:
        out.why = (here / "why").read_text()
    except (OSError, UnicodeError):
        pass
    try:
        out.head = (here / "head").read_text()
        out.files = sum(len(files) for _, _, files in os.walk(here / "files"))
    except (OSError, UnicodeError):
        pass
    return out


def offered(head_copy: str) -> bool:
    """Whether a turn can have the directory: not when the head has something of that name."""
    return not os.path.lexists(os.path.join(head_copy, NAME))


def restore(copy: str, thread_id: str, agent: str) -> None:
    """Make ``NAME`` in a turn's new writable copy, with what was kept.  Raises OSError if it
    can't."""
    src, dest = _where(thread_id, agent) / "files", os.path.join(copy, NAME)
    if kept(thread_id, agent).head and src.is_dir():  # never files with no label
        snapshot.copy_writable(src, dest)
    else:
        os.mkdir(dest, 0o700)


def save(copy: str, thread_id: str, agent: str, head: str) -> int:
    """Keep what a turn that has ended left in ``NAME`` in its copy, in place of what was kept
    before; how many files.  Raises NotKept or OSError, with what was kept before left as it is."""
    here = _where(thread_id, agent)
    here.mkdir(parents=True, exist_ok=True, mode=0o700)
    new = here / f".tmp-{uuid.uuid4().hex}"
    try:
        (new / "files").mkdir(parents=True, mode=0o700)
        n = _take(os.path.join(copy, NAME), new / "files")
        (new / "head").write_text(head)
        # The label last, so if this stops halfway, nothing counts as kept.
        (here / "head").unlink(missing_ok=True)
        snapshot.remove(here / "files")
        os.rename(new / "files", here / "files")
        os.rename(new / "head", here / "head")
        (here / "why").unlink(missing_ok=True)
        return n
    except (NotKept, OSError) as e:
        (here / "why").write_text(str(e) if isinstance(e, NotKept) else f"it could not be copied ({e.strerror})")
        raise
    finally:
        snapshot.remove(new)


def _take(src: str, dest: Path) -> int:
    """Copy the regular files and directories in ``src`` to ``dest``, by descriptor, through no
    link; how many files."""
    entries = files = size = 0

    def stop(e: OSError) -> None:
        raise e
    fd = os.open(src, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for d, subdirs, names, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=stop):
            entries += len(subdirs) + len(names)
            if entries > MAX_FILES:
                raise NotKept(f"over {MAX_FILES} files or directories")
            for name in subdirs:  # a link to a directory among them: left out, as every link is
                if stat.S_ISDIR(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                    (dest / d / name).mkdir(mode=0o700)
            for name in names:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    continue
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd), "rb") as f:
                    data = f.read(MAX_BYTES - size + 1)
                size += len(data)
                if size > MAX_BYTES:
                    raise NotKept(f"over {MAX_BYTES >> 20} MiB")
                out = dest / d / name
                out.write_bytes(data)
                out.chmod(0o700 if st.st_mode & 0o100 else 0o600)
                files += 1
    finally:
        os.close(fd)
    return files


def sweep(bus) -> None:
    """Remove what was kept for every thread that is closed or gone."""
    from .db import BusError
    try:
        threads = list(top().iterdir())
    except OSError:
        return
    for p in threads:
        try:
            over = bus.thread(p.name)["status"] in ("resolved", "cancelled")
        except BusError:
            over = True
        if over:
            snapshot.remove(p)
