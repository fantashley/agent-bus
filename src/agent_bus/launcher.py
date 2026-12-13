"""Which bwrap a command turn's sandbox is launched with (#378, t-971591 P4).

Never one found on PATH.  A worker inherits its PATH from whatever started it (a Claude Code
session's MCP server, the user's shell, an SSH command), so a bwrap found there made the same
machine and config launch, and fingerprint, a command turn differently per caller: evidence
`agent-bus doctor --live` recorded from one didn't cover a turn started from another.

The candidates, in order (``candidates``):

1. ``bwrap_path`` in agent-bus's config, when set: that file and no other.  One that is missing or
   unusable is a setup error, never a reason to look further.
2. The fixed system places (``FIXED``): NixOS's system profile, then the distribution's.
3. For Codex only, the bwrap Codex ships beside its own executable (``bundled``), which Codex
   itself falls back to when it finds no system one (codex-rs/linux-sandbox, bundled_bwrap.rs).

The first that is an executable file, and that the caller can use (``find``'s ``usable``), is the
one: agent-bus's broker runs it by its path (``broker``); Codex finds a copy of it first on its
commands' PATH (``peers.CodexAdapter.pinned_bwrap``).  None: the turn runs no commands, and
``Found.why`` says what was looked for (``remedy`` what to do).

Nothing here is Linux-only at import; ``supported`` says whether bwrap is used at all here.
"""

from __future__ import annotations

import os
import platform
import stat
import subprocess
from dataclasses import dataclass

# Where a system bwrap is looked for when ``bwrap_path`` isn't set.
FIXED = ("/run/current-system/sw/bin/bwrap", "/usr/bin/bwrap", "/bin/bwrap")
# What Codex needs of a bwrap it finds on PATH, or it uses its bundled one instead
# (``system_bwrap_capabilities`` in codex-rs/linux-sandbox/src/launcher.rs, codex 0.175.0): its
# --help must name these.  A pinned bwrap that lacked them would be fingerprinted and not run.
CODEX_FLAGS = ("--as-pid-1", "--perms")
HELP_TIMEOUT_S = 10


@dataclass(frozen=True)
class Found:
    path: str | None = None     # the bwrap, by its real location
    source: str | None = None   # "config", "system" or "bundled"
    why: str | None = None      # with no path: what was looked for and why none will do


def supported() -> bool:
    """Whether command turns are sandboxed with bwrap on this system (Linux)."""
    return platform.system() == "Linux"


def remedy(participant: str | None = None) -> str:
    """What to do about a bwrap that can't be found or used."""
    return ("set `bwrap_path` in agent-bus's config to a bwrap's absolute path, or install bubblewrap, then run "
            f"`agent-bus doctor --live{' --agent ' + participant if participant else ''}`")


def bundled(exe: str | None) -> list[str]:
    """Where Codex keeps its own bwrap, for the codex executable ``exe``: codex-resources/ in its
    package (the executable is in the package's bin/) or beside it, or bwrap beside it."""
    if not exe:
        return []
    d = os.path.dirname(os.path.realpath(exe))
    return [os.path.join(os.path.dirname(d), "codex-resources", "bwrap"), os.path.join(d, "codex-resources", "bwrap"),
            os.path.join(d, "bwrap")]


def candidates(config, codex_exe: str | None = None) -> list[tuple[str, str]]:
    """(source, path) of each place to look, in order."""
    configured = getattr(config, "bwrap_path", None) if config is not None else None
    if configured:
        return [("config", configured)]
    return [("system", p) for p in FIXED] + [("bundled", p) for p in bundled(codex_exe)]


def _not_a_program(path: str) -> str | None:
    """Why ``path`` isn't a file this user can run, or None."""
    try:
        st = os.stat(path)
    except OSError as e:
        return "is missing" if isinstance(e, FileNotFoundError) else f"can't be read ({e.strerror or e})"
    if not stat.S_ISREG(st.st_mode):
        return "is not a file"
    if not os.access(path, os.X_OK):
        return "is not executable"
    return None


def find(config, usable=None, codex_exe: str | None = None) -> Found:
    """The first candidate that is an executable file and that ``usable(real path)`` has nothing
    against (it returns why not, or None); with ``codex_exe``, Codex's own bwrap is a candidate
    too.  A configured ``bwrap_path`` is the only candidate."""
    if not supported():
        return Found(why=f"bwrap sandboxes commands only on Linux (this is {platform.system()})")
    missing: list[str] = []
    unusable: list[str] = []
    for source, path in candidates(config, codex_exe):
        why = _not_a_program(path)
        real = os.path.realpath(path)
        if why is None and usable is not None:
            why = usable(real)
        if why is None:
            return Found(real, source)
        if source == "config":
            return Found(why=f"bwrap_path ({path}) {why}")
        (missing if why == "is missing" else unusable).append(path if why == "is missing" else f"{path} {why}")
    parts = unusable + ([f"no bwrap at {', '.join(missing)}"] if missing else [])
    return Found(why="no usable bwrap (bubblewrap): " + "; ".join(parts))


_HELP: dict[tuple, str | None] = {}


def codex_takes(real: str) -> str | None:
    """Why Codex wouldn't run the bwrap ``real`` when it finds it on PATH, or None: its --help
    names ``CODEX_FLAGS``, the test Codex applies.  Run once per file (by its identity)."""
    try:
        st = os.stat(real)
    except OSError as e:
        return f"can't be read ({e.strerror or e})"
    key = (real, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    if key not in _HELP:
        try:
            out = subprocess.run([real, "--help"], capture_output=True, text=True, timeout=HELP_TIMEOUT_S,
                                 stdin=subprocess.DEVNULL, cwd="/", env={"PATH": os.defpath})
            text = out.stdout + out.stderr
            lacks = [f for f in CODEX_FLAGS if f not in text]
            _HELP[key] = f"lacks {' and '.join(lacks)}, so Codex would use another one" if lacks else None
        except (OSError, subprocess.SubprocessError) as e:
            return f"could not be run ({e})"
    return _HELP[key]
