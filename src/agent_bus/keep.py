"""A reviewer's own small files, kept from one pass of a review to its next (#445, design t-4a3c70 P6).

Each turn that may run commands works in a new copy of the head, removed when it ends, so a reviewer
wrote its reproduction scripts again on every pass.  What it leaves in ``NAME`` in its copy is now
read once the turn's CLI and every command it started are gone (``take``), stored (``put``), and
written into the same reviewer's next copy (``make``).  The store is one file per participant,

    <state>/kept/<bus>/<thread>/<participant>.json    the files, and the head of the pass that left them

replaced whole, so it is one pass's files or another's, never a mix or none.  It is in agent-bus's
state, which no command can read, and nothing is mounted or granted for it.  Commands also ran the
reviewed head's code, which can write there too, so the files are only data to agent-bus (regular
files, within the caps, never a link followed), go to no other participant and no other thread, and
the prompt says where they are from.  They go once the thread is closed (``sweep``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import config as cfg
from . import snapshot

NAME = ".agent-bus-keep"
MAX_FILES = 64
MAX_BYTES = 1024 * 1024
# Only where a turn's commands are known to be gone once its CLI is: in a pid namespace, on Linux.
# macOS has none, so a command there may outlive its turn (codex-2 on PR #457).
CONFINED = sys.platform == "linux"


class NotKept(Exception):
    """Why a turn's files weren't kept."""


@dataclass
class Kept:
    files: dict[str, tuple[bool, str]] = field(default_factory=dict)  # path: (executable, base64)
    head: str = ""  # of the pass that left them
    why: str = ""   # why what a later turn left there wasn't kept, if it wasn't


def top() -> Path:
    """Per bus database, like the snapshots."""
    return cfg.state_dir() / "kept" / snapshot.root().name


def _where(thread_id: str, agent: str) -> Path:
    # A participant's name by its digest: it names a file whatever is in it.
    return top() / thread_id / f"{hashlib.sha256(agent.encode()).hexdigest()[:16]}.json"


def load(thread_id: str, agent: str) -> Kept:
    """What ``agent`` has from its earlier passes on the thread.  Raises OSError if that can't be
    read, which isn't the same as nothing."""
    try:
        kept = Kept(**json.loads(_where(thread_id, agent).read_bytes()))
        kept.files = {p: (runs, data) for p, (runs, data) in kept.files.items()}  # as ``take`` has them
        return kept
    except (FileNotFoundError, ValueError, TypeError):
        return Kept()


def put(thread_id: str, agent: str, kept: Kept) -> None:
    """Store ``kept`` in place of what ``agent`` had.  Raises OSError, with that left as it is."""
    here = _where(thread_id, agent)
    here.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    new = here.with_name(f".tmp-{uuid.uuid4().hex}")  # one a dead worker left goes with the thread's
    try:
        new.write_text(json.dumps(asdict(kept)))
        os.replace(new, here)
    finally:
        new.unlink(missing_ok=True)


def offered(head_copy: str) -> bool:
    """Whether a turn can have the directory: not when the head's copy has something of that name,
    nor on macOS."""
    return CONFINED and not os.path.lexists(os.path.join(head_copy, NAME))


def make(copy: str, kept: Kept) -> None:
    """Make ``NAME`` in a turn's new writable copy, with what was kept.  Raises OSError if it
    can't, with none of it there."""
    dest = Path(copy, NAME)
    try:
        dest.mkdir(mode=0o700)
        for rel, (runs, data) in kept.files.items():
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            out.write_bytes(base64.b64decode(data))
            out.chmod(0o700 if runs else 0o600)
    except OSError:
        snapshot.remove(dest)
        raise


def take(copy: str) -> dict[str, tuple[bool, str]]:
    """The regular files in ``NAME`` in the copy of a turn that has ended, read by descriptor and
    through no link.  Raises NotKept over a cap, or OSError."""
    entries = size = 0
    out: dict[str, tuple[bool, str]] = {}

    def stop(e: OSError) -> None:
        raise e
    fd = os.open(os.path.join(copy, NAME), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for d, subdirs, names, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=stop):
            entries += len(subdirs) + len(names)
            if entries > MAX_FILES:
                raise NotKept(f"over {MAX_FILES} files or directories")
            for name in names:
                if not stat.S_ISREG(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                    continue
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd), "rb") as f:
                    mode = os.fstat(f.fileno()).st_mode
                    if not stat.S_ISREG(mode):
                        continue
                    data = f.read(MAX_BYTES - size + 1)
                size += len(data)
                if size > MAX_BYTES:
                    raise NotKept(f"over {MAX_BYTES >> 20} MiB")
                out[os.path.normpath(os.path.join(d, name))] = (bool(mode & 0o100), base64.b64encode(data).decode())
    finally:
        os.close(fd)
    return out


def sweep(bus, only: str | None = None) -> None:
    """Remove what was kept for every thread (or ``only`` one) that is closed or gone: decided and
    done in one transaction, as ``put`` is, so a thread reopened meanwhile keeps its files."""
    from .db import BusError
    try:
        threads = [p for p in top().iterdir() if only in (None, p.name)]
    except OSError:
        return
    for p in threads:
        with bus.tx():
            try:
                over = bus.thread(p.name)["status"] in ("resolved", "cancelled")
            except BusError:
                over = True
            if over:
                snapshot.remove(p)
