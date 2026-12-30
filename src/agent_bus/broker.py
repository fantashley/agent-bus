"""Commands for a reviewer whose own CLI can't confine them: agent-bus runs them (#17, t-ea190e).

Antigravity's ``--sandbox`` passes agy's whole environment to the commands it runs, leaves the host
``/tmp`` and every workspace directory writable, and leaves agy's own token, state and local
server reachable only behind that one sandbox (live probes, agy 1.5.27, 2026-12-11).  So an agy
review turn that may run commands doesn't run them itself: it calls the ``run_command`` tool of
the agent-bus MCP server agy already loads, and that server runs each one here, in agent-bus's
own bubblewrap sandbox, built by construction rather than by masking:

- **filesystem:** an allowlist, not the host root: the system directories (``/usr``, ``/bin``,
  ``/sbin``, ``/lib*``, ``/nix/store``), named ``/etc`` entries, the real directories in the
  repo's ``review_path`` (first on the commands' PATH) and on PATH (none in, or holding, a path
  commands can't read), read-only;
  the turn's copy of the head read-write; the job's own read slot read-only; an empty tmpfs for
  ``/tmp`` and ``$HOME``.  No ``/run``, ``/var`` or ``/nix/var``: no host socket, agent CLI home,
  credential store or agent-bus state is there at all;
- **network:** a network namespace of its own: no network, and no host loopback;
- **Unix sockets:** refused by a seccomp filter (``socket(AF_UNIX)`` and io_uring), wherever a
  socket file might be bound;
- **environment:** a fixed allowlist: no credential, no agy token;
- **processes:** a pid namespace and a session of their own, killed at the call's time limit,
  when the server exits (``--die-with-parent``), and by the worker after the turn (``reap``).

The worker grants this per turn with a spec file (``write_spec``): the server's environment names
it (``SPEC_ENV``), and only a server whose ``AGENT_BUS_PEER`` matches the spec's tag, before its
deadline, may use it.  Linux only, with bwrap; not dependent on Nix.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import stat
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config as cfg
from . import launcher, procinfo, snapshot

# The variable a command turn's CLI environment names its spec file in (worker -> agy -> server).
SPEC_ENV = "AGENT_BUS_COMMANDS"
SPEC_NAME = "spec.json"
PIDS_NAME = "pids"
# One command's time limit, at most; less when the turn has less left.
MAX_TIMEOUT_S = 120
DEFAULT_TIMEOUT_S = 60
# What a call returns of a command's output (stdout and stderr together): its head and tail.
OUTPUT_CAP = 30_000
# Kept back from the turn's end, so a command never outlives the turn's own time limit.
DEADLINE_MARGIN_S = 5

# Read-only system directories, where they exist (a symlink, such as a merged-/usr /bin, stays one).
SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/nix/store")
# /etc entries the tools need (users, name lookup, the loader, certificates, terminfo); nothing
# else under /etc is visible.  NixOS keeps most of them as links into /etc/static.
ETC_ENTRIES = ("passwd", "group", "nsswitch.conf", "hosts", "host.conf", "localtime", "zoneinfo", "ld.so.cache",
               "ld.so.conf", "ld.so.conf.d", "ssl", "pki", "ca-certificates", "ca-certificates.conf", "alternatives",
               "profiles", "static", "os-release", "protocols", "services", "mime.types", "gitconfig", "inputrc",
               "terminfo", "locale.alias", "locale.conf", "environment.d")
# Re-created as a symlink where the host has one: NixOS's system profile (its sw/bin is on PATH).
SYMLINKS = ("/run/current-system",)


_PROBE: dict[str, tuple[float, str | None]] = {}


def bwrap_path(config: cfg.Config | None = None) -> str | None:
    """The bwrap the setup test and every command use (codex-9), by its real location: the
    configured ``bwrap_path``, else one in a fixed system place (``launcher.find``); never one
    found on PATH, which is whatever started this process's (#378)."""
    return launcher.find(config).path


PROBE_TTL_S = 600


def unavailable(config: cfg.Config | None = None, bwrap: str | None = None,
                participant: str | None = None) -> str | None:
    """Why this host can't run broker commands, or None: Linux on x86_64 or aarch64 (the seccomp
    filter's architectures), with a bwrap (``bwrap``: a turn's granted one; else ``bwrap_path``)
    that can set up the sandbox's namespaces here (a host or container may refuse user or
    network namespaces: codex-4).  The setup is tried for real, at most every ``PROBE_TTL_S``."""
    if platform.system() != "Linux":
        return f"agent-bus runs a reviewer's brokered commands only on Linux (this is {platform.system()})"
    if _arch() is None:
        return f"agent-bus's seccomp filter has no build for {platform.machine()}"
    if bwrap is None:
        found = launcher.find(config)
        if found.path is None:
            return f"{found.why}: {launcher.remedy(participant)}"
        bwrap = found.path
    cached = _PROBE.get(bwrap)
    if cached is None or time.time() - cached[0] > PROBE_TTL_S:
        cached = (time.time(), _probe(bwrap))
        _PROBE[bwrap] = cached
    return cached[1]


def file_sha256(path: str) -> str | None:
    """The SHA-256 of ``path``'s bytes, or None if it can't be read."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _probe(bwrap: str) -> str | None:
    """Set up the sandbox's namespaces, seccomp filter and mounts around ``true``."""
    rfd, wfd = os.pipe()
    try:
        os.write(wfd, seccomp_filter(_arch()))
        os.close(wfd)
        wfd = -1
        argv = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--seccomp", str(rfd),
                "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for d in SYSTEM_DIRS:
            if os.path.lexists(d):
                argv += (["--symlink", os.readlink(d), d] if os.path.islink(d) else ["--ro-bind", d, d])
        out = subprocess.run([*argv, "--remount-ro", "/", "--", _shell(), "-c", "exit 0"], capture_output=True,
                             text=True, timeout=30,
                             stdin=subprocess.DEVNULL, pass_fds=(rfd,), env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"bwrap could not be run ({e})"
    finally:
        os.close(rfd)
        if wfd >= 0:
            os.close(wfd)
    if out.returncode != 0:
        why = (out.stderr.strip().splitlines() or ["no output"])[-1][:200]
        return f"bwrap can't set up the sandbox here ({why})"
    return None


# ---------------------------------------------------------------- seccomp (classic BPF)

_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
_SOCKET_NR = {"x86_64": 41, "aarch64": 198}
_SOCKETPAIR_NR = {"x86_64": 53, "aarch64": 199}
_IO_URING_NRS = (425, 426, 427)  # io_uring_setup, _enter, _register: the same on both
_X32_BIT = 0x40000000
_AF_UNIX, _AF_INET, _AF_INET6, _AF_NETLINK = 1, 2, 10, 16
_SOCK_STREAM, _SOCK_SEQPACKET = 1, 5
_SOCK_TYPE_MASK = 0xF  # the type, without SOCK_NONBLOCK and SOCK_CLOEXEC
_RET_ALLOW = 0x7FFF0000
_RET_ERRNO = 0x00050000
_EPERM, _EACCES = 1, 13
_LD_W_ABS, _JEQ_K, _JGE_K, _RET_K, _AND_K = 0x20, 0x15, 0x35, 0x06, 0x54


def _arch() -> str | None:
    m = platform.machine().lower()
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(m)


def seccomp_filter(arch: str) -> bytes:
    """The filter every broker command runs under: nothing outside the sandbox is reachable through
    a socket, wherever one is bound (allowlists, t-6daba8):

    - ``socket()`` only for AF_INET, AF_INET6 (the sandbox's own network namespace: a loopback of
      its own, nothing else) and AF_NETLINK (address lookups); any other family, Unix and vsock
      included, fails with EACCES;
    - ``socketpair()`` only for a Unix stream or seqpacket pair, connected to each other only (tools
      use them between their own processes); a datagram pair (SOCK_DGRAM, or SOCK_RAW, which the
      kernel makes one), whose sockets could ``sendto`` a host pathname socket, fails with EACCES;
    - io_uring fails with EPERM (its socket operation would bypass the check), and so does any
      syscall of another ABI (i386 or x32 on x86_64, whose socketcall would too).

    Everything else is allowed."""
    deny, deny_sock = _RET_ERRNO | _EPERM, _RET_ERRNO | _EACCES
    # (label, code, true label, false label, k); a missing label is the next instruction.
    prog: list[tuple] = [
        ("arch", _LD_W_ABS, None, None, 4),
        (None, _JEQ_K, "nr", "deny", _AUDIT_ARCH[arch]),
        ("nr", _LD_W_ABS, None, None, 0),
        (None, _JGE_K, "deny", None, _X32_BIT),
        (None, _JEQ_K, "socket", None, _SOCKET_NR[arch]),
        (None, _JEQ_K, "pair", None, _SOCKETPAIR_NR[arch]),
        (None, _JEQ_K, "deny", None, _IO_URING_NRS[0]),
        (None, _JEQ_K, "deny", None, _IO_URING_NRS[1]),
        (None, _JEQ_K, "deny", "allow", _IO_URING_NRS[2]),
        ("socket", _LD_W_ABS, None, None, 16),          # args[0], the family (low 32 bits)
        (None, _JEQ_K, "allow", None, _AF_INET),
        (None, _JEQ_K, "allow", None, _AF_INET6),
        (None, _JEQ_K, "allow", "deny_sock", _AF_NETLINK),
        ("pair", _LD_W_ABS, None, None, 16),            # args[0]: the family
        (None, _JEQ_K, None, "deny_sock", _AF_UNIX),
        (None, _LD_W_ABS, None, None, 24),              # args[1]: the type
        (None, _AND_K, None, None, _SOCK_TYPE_MASK),
        (None, _JEQ_K, "allow", None, _SOCK_STREAM),
        (None, _JEQ_K, "allow", "deny_sock", _SOCK_SEQPACKET),
        ("deny_sock", _RET_K, None, None, deny_sock),
        ("deny", _RET_K, None, None, deny),
        ("allow", _RET_K, None, None, _RET_ALLOW),
    ]
    where = {ins[0]: n for n, ins in enumerate(prog) if ins[0]}
    out = []
    for n, (_, code, jt, jf, k) in enumerate(prog):
        rel = (lambda lab: 0 if lab is None else where[lab] - n - 1)
        out.append(struct.pack("=HBBI", code, rel(jt), rel(jf), k))
    return b"".join(out)


# ---------------------------------------------------------------- the per-turn grant

# Beside the copy, in the grant's directory: the grant, the command sandboxes started under it,
# the lock that orders their starts against the worker's reap, and the mark that ends the grant.
LOCK_NAME = "lock"
REVOKED_NAME = "revoked"
# Names the worker's work root in the CLI's environment, with the grant (codex-5): the MCP server
# may run with another HOME or XDG_STATE_HOME than the worker, so it doesn't work it out itself.
WORK_ENV = "AGENT_BUS_WORK_ROOT"


@dataclass
class Spec:
    """One turn's grant: where its commands run and what they may read, and until when."""
    tag: str            # the turn's AGENT_BUS_PEER
    copy: str           # the writable copy of the head (real path), the commands' directory
    deadline: float     # epoch seconds: no command runs past it
    read_dirs: list[str] = field(default_factory=list)   # read-only: the job's read slot
    path_dirs: list[str] = field(default_factory=list)   # read-only: review_path directories
    masked: list[str] = field(default_factory=list)      # the worker's masked_paths
    slot: str | None = None   # the job's read slot
    slot_procs: str | None = None  # the worker's busy record for that slot, which gets each command
    slot_owner: str | None = None  # the worker's allocation of that slot (snapshot.take_slot)
    dir: str = ""             # the spec's own directory (pids, lock)
    # The bwrap the turn's launch gate fingerprinted (#378), by real path and SHA-256: every
    # command runs that file, checked against the digest first.  None (a grant from a build
    # before this): the one ``bwrap_path`` finds.
    bwrap: str | None = None
    bwrap_sha256: str | None = None


def work_top() -> str:
    """The real location of the directory every bus database's work roots are in."""
    return os.path.realpath(snapshot.work_root().parent)


def write_spec(copy: str, tag: str, deadline: float, read_dirs: list[str] = (), path_dirs: list[str] = (),
               slot: str | None = None, masked: list[str] = (), slot_procs: str | None = None,
               slot_owner: str | None = None, bwrap: str | None = None, bwrap_sha256: str | None = None) -> str:
    """Write a turn's spec beside its copy (``<copy>.cmd/spec.json``, never inside it: the commands
    can write only the copy) and return its path.  Raises OSError if it can't."""
    d = Path(copy + ".cmd")
    d.mkdir(mode=0o700)
    data = {"version": 1, "tag": tag, "copy": copy, "deadline": deadline, "read_dirs": list(read_dirs),
            "path_dirs": list(path_dirs), "masked": list(masked), "slot": slot,
            "slot_procs": slot_procs, "slot_owner": slot_owner}
    if bwrap:
        if not bwrap_sha256:
            raise OSError(f"the sandbox's bwrap ({bwrap}) has no digest to pin it by")
        data.update(bwrap=bwrap, bwrap_sha256=bwrap_sha256)
    path = d / SPEC_NAME
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    return str(path)


class SpecError(Exception):
    pass


def load_spec(env: dict[str, str] | os._Environ | None = None, now: float | None = None) -> Spec:
    """The grant named by ``SPEC_ENV`` in ``env``, checked: a regular file of this user's, mode
    0600, in a directory of its own beside a copy under agent-bus's work root (``WORK_ENV``, as
    the worker names it, else this process's), whose tag is this process's ``AGENT_BUS_PEER``,
    which the worker hasn't revoked and whose deadline hasn't passed.  Raises SpecError saying
    why not."""
    env = os.environ if env is None else env
    path = env.get(SPEC_ENV)
    if not path:
        raise SpecError("this turn may not run commands")
    tag = env.get("AGENT_BUS_PEER")
    if not tag:
        raise SpecError("run_in_copy is only for a headless agent-bus reviewer")
    work = env.get(WORK_ENV) or work_top()
    real = os.path.realpath(path)
    # <work top>/<bus>/<thread>/<copy>.cmd/spec.json, the work top named as snapshot.work_root names it.
    if (not os.path.isabs(work) or not os.path.basename(os.path.realpath(work)).endswith("-work")
            or real != os.path.abspath(path) or os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.dirname(real)))) != os.path.realpath(work)):
        raise SpecError("the command grant is not agent-bus's")
    work = os.path.realpath(work)
    d = os.path.dirname(real)
    if any(os.path.lexists(os.path.join(d, n)) for n in (REVOKED_NAME, SPEC_NAME + ".ended")):
        raise SpecError("this turn's time for commands is up")
    try:
        st = os.lstat(real)
        dst = os.lstat(os.path.dirname(real))
    except OSError as e:
        raise SpecError(f"the command grant can't be read ({e.strerror})") from e
    uid = os.geteuid()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077
            or not stat.S_ISDIR(dst.st_mode) or dst.st_uid != uid or dst.st_mode & 0o077):
        raise SpecError("the command grant is not agent-bus's")
    if os.path.lexists(os.path.join(os.path.dirname(real), REVOKED_NAME)):
        raise SpecError("this turn's time for commands is up")
    try:
        data = json.loads(Path(real).read_text())
    except (OSError, ValueError) as e:
        raise SpecError("the command grant can't be read") from e
    if not isinstance(data, dict) or data.get("version") != 1:
        raise SpecError("the command grant is from another agent-bus version")
    copy, deadline = data.get("copy"), data.get("deadline")
    lists = [data.get("read_dirs") or [], data.get("path_dirs") or [], data.get("masked") or []]
    if (not isinstance(copy, str) or not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
            or not all(isinstance(x, list) and all(isinstance(p, str) and os.path.isabs(p) for p in x)
                       for x in lists)
            or not all(data.get(k) is None or (isinstance(data.get(k), str) and os.path.isabs(data[k]))
                       for k in ("slot", "slot_procs"))
            or not (data.get("slot_owner") is None or isinstance(data.get("slot_owner"), str))
            or (data.get("slot") is not None and not (data.get("slot_procs") and data.get("slot_owner")))
            or not (data.get("bwrap") is None or (isinstance(data["bwrap"], str) and os.path.isabs(data["bwrap"])
                                                  and isinstance(data.get("bwrap_sha256"), str)))):
        raise SpecError("the command grant is malformed")
    if data.get("tag") != tag:
        raise SpecError("the command grant belongs to another turn")
    if os.path.dirname(real) != copy + ".cmd" or not _inside(copy, work) or not os.path.isdir(copy):
        raise SpecError("the command grant's copy is gone")
    if (time.time() if now is None else now) >= deadline - DEADLINE_MARGIN_S:
        raise SpecError("this turn's time for commands is up")
    return Spec(tag=tag, copy=copy, deadline=float(deadline), read_dirs=lists[0], path_dirs=lists[1],
                masked=lists[2], slot=data.get("slot"), slot_procs=data.get("slot_procs"),
                slot_owner=data.get("slot_owner"), dir=os.path.dirname(real),
                bwrap=data.get("bwrap"), bwrap_sha256=data.get("bwrap_sha256"))


def _inside(path: str, top: str) -> bool:
    return path == top or path.startswith(top.rstrip(os.sep) + os.sep)


# ---------------------------------------------------------------- the sandbox


def masked_paths(config: cfg.Config | None = None) -> list[str]:
    """Paths a command may never read, wherever they are (a credential linked into /nix/store
    included: codex-1): the credential stores, agent CLI homes and agent-bus's state and copies as
    ``peers.credential_paths`` lists them (every participant's), and the read slots."""
    from .peers import credential_paths, participant_envs
    also = participant_envs(config) if config is not None else ()
    return credential_paths(extra=(snapshot.slot_top(), work_top()), also=also)


# Never bound whole from PATH or review_path, whatever they hold: the host's top-level directories
# (sockets, devices, other users' files), only directories below them.
TOP_DIRS = frozenset({"/", "/etc", "/run", "/var", "/home", "/root", "/proc", "/sys", "/dev", "/tmp", "/nix",
                      "/nix/var", "/usr", "/opt", "/srv", "/mnt", "/media", "/boot"})


def usable_dir(d: str, masked: list[str]) -> str | None:
    """``d``'s real location if a command may read it: an existing directory below the host's
    top-level ones, not in or holding a masked path; else None."""
    real = os.path.realpath(d)
    if (real in TOP_DIRS or real.startswith("/run/user/") or not os.path.isdir(real)
            or any(_inside(real, m) or _inside(m, real) for m in masked)):
        return None
    return real


def _fixed_binds(masked: list[str] = ()) -> list[tuple[str, str]]:
    """The system directories and /etc entries every sandbox gets: ("dir", path) to bind read-only,
    ("link", path) to re-create as a symlink; none inside a masked path (codex-1: a masked
    path inside one of them is covered again by ``bwrap_argv``)."""
    out = []
    for p in [*SYSTEM_DIRS, *(os.path.join("/etc", n) for n in ETC_ENTRIES)]:
        if not os.path.lexists(p) or any(_inside(p, m) or _inside(os.path.realpath(p), m) for m in masked):
            continue
        out.append(("link" if os.path.islink(p) else "dir", p))
    return out


def sandbox_path(path: str, extra: list[str], masked: list[str]) -> tuple[str, list[str]]:
    """The PATH a command gets and the directories bound for it (codex-6): each of ``extra`` (the
    review_path directories, first so a host tool can't shadow them, #319), then each entry of
    ``path``, by its real location, kept when a fixed mount already holds it or it is
    ``usable_dir``, in order and once each; relative entries dropped.  The broker's own bwrap
    comes from ``bwrap_path`` (the config, or a fixed place), never this one."""
    fixed = [p for kind, p in _fixed_binds(masked) if kind == "dir"]
    keep: list[str] = []
    bind: list[str] = []
    for d in [*extra, *path.split(os.pathsep)]:
        if not os.path.isabs(d):
            continue
        real = os.path.realpath(d)
        if any(_inside(real, f) for f in fixed) and os.path.isdir(real) \
                and not any(_inside(real, m) for m in masked):
            pass
        else:
            real = usable_dir(d, masked)
            if real is None:
                continue
            if not any(_inside(real, b) for b in bind):
                bind.append(real)
        if real not in keep:
            keep.append(real)
    return os.pathsep.join(keep), bind


def runs(file: str, bound: list[str] | None, masked: list[str], links: list[str] = ()) -> bool:
    """Whether a sandboxed command could run ``file`` (absolute): an executable, followed one path
    component at a time, whose every step is there too (codex-3 of t-737051): in one of
    ``bound``, the directories mounted (None: the whole filesystem is), a directory above one, or
    one of ``links``, symlinks re-created there; and nothing on the way in a ``masked`` path."""
    if not (os.path.isfile(file) and os.access(file, os.X_OK)):
        return False
    shown = lambda p: bound is None or any(_inside(p, b) for b in bound)  # noqa: E731
    above = lambda p: any(_inside(m, p) for m in [*(bound or []), *links])  # noqa: E731
    here, todo, followed = "/", file.split("/")[::-1], 0
    while todo:
        part = todo.pop()
        if part in ("", "."):
            continue
        if part == "..":
            here = os.path.dirname(here)
            continue
        p = os.path.join(here, part)
        if any(_inside(p, m) for m in masked):
            return False
        if not os.path.islink(p):
            if not (shown(p) or above(p)):
                return False
            here = p
            continue
        followed += 1
        if followed > 40 or not (shown(p) or p in links):
            return False
        target = os.readlink(p)
        here = "/" if target.startswith("/") else here
        todo += target.split("/")[::-1]
    return shown(here)


def finds(path: str, extra: list[str], masked: list[str]):
    """A function saying whether a command in the sandbox finds a name on its PATH
    (``sandbox_path``, of the same arguments), given what ``bwrap_argv`` mounts there."""
    kept, bind = sandbox_path(path, extra, masked)
    fixed = _fixed_binds(masked)
    bound = [p for kind, p in fixed if kind == "dir"] + bind
    links = [p for kind, p in fixed if kind == "link"] + list(SYMLINKS)
    entries = [d for d in kept.split(os.pathsep) if d]
    return lambda name: any(runs(os.path.join(d, name), bound, masked, links) for d in entries)


def bwrap_argv(spec: Spec, path: str, home: str, masked: list[str], seccomp_fd: int,
               bwrap: str | None = None) -> list[str]:
    """The bwrap command line one command runs under (see the module docstring), before its
    ``sh -c``.  ``path``: the agent-bus PATH, whose directories are bound read-only where they
    aren't already (and usable)."""
    # The tmpfs mounts first: a bind under $HOME (a PATH directory, the copy) goes on top of it.
    argv = [bwrap or spec.bwrap or bwrap_path() or "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--seccomp", str(seccomp_fd),
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", home]
    bound: list[str] = []
    for kind, p in _fixed_binds(masked):
        if kind == "link":
            argv += ["--symlink", os.readlink(p), p]
        else:
            argv += ["--ro-bind", p, p]
            bound.append(p)
    for p in SYMLINKS:
        if os.path.islink(p):
            argv += ["--symlink", os.readlink(p), p]
    for d in sandbox_path(path, spec.path_dirs, masked)[1]:
        argv += ["--ro-bind", d, d]
        bound.append(d)
    # A masked path inside anything bound so far is hidden again (codex-1): a credential store
    # linked into /nix/store, say.  Before the copy and the slot go in: the work root and the slots
    # are masked paths too.
    for m in masked:
        if not any(_inside(m, b) for b in bound) or os.path.islink(m):
            continue
        if os.path.isdir(m):
            argv += ["--tmpfs", m]
        elif os.path.isfile(m):
            argv += ["--ro-bind", "/dev/null", m]
    for d in spec.read_dirs:
        if os.path.isdir(d):
            argv += ["--ro-bind", d, d]
    # The root itself (bwrap's tmpfs, holding the mount points) read-only: only the copy, /tmp and
    # $HOME are writable, and only the copy outlives the call.
    argv += ["--bind", spec.copy, spec.copy, "--remount-ro", "/", "--chdir", spec.copy]
    return argv


def command_env(spec: Spec, path: str, home: str) -> dict[str, str]:
    """The whole environment a command gets: no credential, no shell startup file.  ``path``: the
    sandbox's own (``sandbox_path``).  TMPDIR, TMP and TEMP are the copy's own temporary directory
    (``snapshot.copy_tmp``, #374: as a Codex turn's commands get it, and its files last between
    calls), made again if a command removed it; the sandbox's /tmp if it can't be."""
    tmp = snapshot.copy_tmp(spec.copy) or "/tmp"
    env = {"PATH": path, "HOME": home, "TMPDIR": tmp, "TMP": tmp, "TEMP": tmp, "TERM": "dumb",
           "AGENT_BUS_PEER": spec.tag, "GIT_TERMINAL_PROMPT": "0", "ZDOTDIR": "/nonexistent-agent-bus",
           "BASH_ENV": "", "ENV": "",
           "PAGER": "cat", "GIT_PAGER": "cat"}
    for k in ("LANG", "LC_ALL", "USER", "LOGNAME", "TZ"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def _shell() -> str:
    """A POSIX shell inside the sandbox: /bin and /usr are bound (or linked) as on the host."""
    for sh in ("/bin/sh", "/usr/bin/sh"):
        if os.path.exists(sh):
            return sh
    return shutil.which("sh") or "/bin/sh"


@dataclass
class Result:
    exit_code: int | None
    output: str
    timed_out: bool = False
    omitted: int = 0  # bytes of output left out of the middle


def granted_bwrap(spec: Spec, config: cfg.Config | None = None) -> str:
    """The bwrap ``spec``'s commands run under: the one its grant names, when its bytes are still
    the ones the turn's launch gate fingerprinted (#378: what was gated is what runs, never a
    second lookup); a grant without one (an older build's) gets ``bwrap_path``'s.  Raises
    SpecError when that file changed or there is none."""
    if spec.bwrap:
        if file_sha256(spec.bwrap) != spec.bwrap_sha256:
            raise SpecError(f"the sandbox's bwrap ({spec.bwrap}) changed or went away since this turn started: "
                            "no commands this turn")
        return spec.bwrap
    found = launcher.find(config)
    if found.path is None:
        raise SpecError(f"{found.why}: {launcher.remedy()}")
    return found.path


def run(spec: Spec, command: str, timeout_s: float | None = None, config: cfg.Config | None = None) -> Result:
    """Run ``command`` with ``sh -c`` in ``spec``'s sandbox; its exit code and output (head and
    tail).  Returns once the sandbox is gone, every process in it included.  Raises SpecError when
    it can't run (no time left, the grant revoked, no sandbox here)."""
    bwrap = granted_bwrap(spec, config)
    why = unavailable(config, bwrap)
    if why:
        raise SpecError(why)
    if spec.dir in _REVOKED:
        raise SpecError("a command's sandbox didn't end: no more commands this turn")
    asked = DEFAULT_TIMEOUT_S if timeout_s is None else max(1.0, float(timeout_s))
    if min(asked, MAX_TIMEOUT_S, spec.deadline - DEADLINE_MARGIN_S - time.time()) < 1:
        raise SpecError("this turn's time for commands is up")
    home = os.path.expanduser("~")
    if not os.path.isabs(home) or home == "/":
        home = "/home/agent-bus"
    masked = sorted(set(masked_paths(config)) | set(spec.masked))
    path, _ = sandbox_path(os.environ.get("PATH", "/usr/bin:/bin"), spec.path_dirs, masked)
    proc, recs = _start(spec, bwrap_argv(spec, os.environ.get("PATH", "/usr/bin:/bin"), home, masked, -1, bwrap),
                        command, command_env(spec, path, home))
    # The time left counted from when the gate opened (codex-1, t-80e0fb: setup takes time too).
    limit = max(0.0, min(asked, MAX_TIMEOUT_S, spec.deadline - DEADLINE_MARGIN_S - time.time()))
    out = _Capped(OUTPUT_CAP)
    reader = threading.Thread(target=out.drain, args=(proc.stdout,), daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        gone = _end(recs, wait_s=10)
        if gone:
            proc.wait()
    if not gone:
        # A sandbox that didn't end (codex-2, t-6daba8): no command starts in this copy any more,
        # and the worker's reap, which finds it recorded, keeps the copy and the slot.
        _REVOKED.add(spec.dir)  # this server starts nothing more for the grant, even if the mark fails
        revoke(spec.dir)
        raise SpecError("a command's sandbox didn't end: no more commands this turn")
    reader.join(timeout=5)
    return Result(exit_code=None if timed_out else proc.returncode, output=out.text(), timed_out=timed_out,
                  omitted=out.omitted)


# Inside the sandbox, the command waits at this gate (stdin) until the sandbox is recorded for
# ``reap`` and on the read slot: bwrap (the monitor) and the pid namespace's init, which the kernel
# lets finish exiting only once every other process in the namespace is gone (codex-2, t-6daba8).
# A sandbox that isn't recorded, because this server died or the record failed, reads end-of-file
# and exits without running anything.
_GATE = 'read _go || exit 125; exec {sh} -c "$0" </dev/null'
INFO_TIMEOUT_S = 15


def _start(spec: Spec, argv: list[str], command: str, env: dict[str, str]) -> tuple[subprocess.Popen, list]:
    """Start one command's sandbox and record it, under the grant's lock: the worker's ``reap``
    (and a sweep's) takes it exclusively and marks the grant revoked, so a start is either
    recorded before the reap reads the record, or sees the mark (or the grant gone) and doesn't
    happen.  Returns the monitor and the records [(pid, start time)] of the monitor and the
    namespace's init."""
    import fcntl
    lock_path = os.path.join(spec.dir, LOCK_NAME)
    try:
        lock = os.open(lock_path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise SpecError("this turn's time for commands is up") from e
    try:
        fcntl.flock(lock, fcntl.LOCK_SH)
        # The lock still the grant's (not one a reap unlinked with its directory meanwhile), the
        # grant still there, not revoked.
        try:
            same = os.path.samestat(os.fstat(lock), os.lstat(lock_path))
            os.lstat(os.path.join(spec.dir, SPEC_NAME))
        except OSError:
            same = False
        if not same or os.path.lexists(os.path.join(spec.dir, REVOKED_NAME)) or spec.dir in _REVOKED:
            raise SpecError("this turn's time for commands is up")
        fds: list[int] = []  # every pipe end this call still holds, closed on every path (codex-6)
        try:
            rfd, wfd = os.pipe()
            fds += [rfd, wfd]
            ir, iw = os.pipe()
            fds += [ir, iw]
            os.write(wfd, seccomp_filter(_arch()))
            os.close(wfd)
            fds.remove(wfd)
            i = argv.index("--seccomp") + 1
            argv = [*argv[:i], str(rfd), "--info-fd", str(iw), *argv[i + 1:]]
            proc = subprocess.Popen([*argv, "--", _shell(), "-c", _GATE.format(sh=_shell()), command],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, pass_fds=(rfd, iw), start_new_session=True)
            for fd in (rfd, iw):  # the sandbox's ends: bwrap has them now
                os.close(fd)
                fds.remove(fd)
            recs: list[tuple[int, str]] = []
            try:
                recs.append(_record(spec, proc.pid))
                recs.append(_record(spec, _child_pid(ir, proc)))
                # Still in time, and not ended meanwhile, as the gate opens (codex-1, t-80e0fb).
                if time.time() >= spec.deadline - DEADLINE_MARGIN_S - 1 or spec.dir in _REVOKED:
                    raise SpecError("this turn's time for commands is up")
                proc.stdin.write(b"go\n")
                proc.stdin.close()
            except BaseException:
                _end([*recs, (proc.pid, None)], wait_s=10)
                proc.kill()
                proc.wait()
                proc.stdout.close()
                raise
        finally:
            for fd in fds:
                os.close(fd)
        return proc, recs
    finally:
        os.close(lock)


def _child_pid(fd: int, proc: subprocess.Popen) -> int:
    """The host pid of the sandbox's pid-namespace init, from bwrap's --info-fd JSON."""
    import select
    buf, end = b"", time.time() + INFO_TIMEOUT_S
    while time.time() < end:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if ready:
            chunk = os.read(fd, 4096)
            buf += chunk
            try:
                pid = json.loads(buf.decode()).get("child-pid")
            except (ValueError, UnicodeError, AttributeError):
                pid = None
            if isinstance(pid, int) and pid > 1:
                return pid
            if not chunk:
                break
        elif proc.poll() is not None:
            break
    raise OSError("bwrap didn't say which process is the sandbox's init")


def _record(spec: Spec, pid: int) -> tuple[int, str]:
    """Note a process of a command's sandbox (pid and start time) for ``reap``, and on the job's
    read slot's busy record (the worker's, named in the grant: codex-5) so the slot stays taken
    while it lives; its record."""
    start = procinfo.start_time(pid)
    if not start:
        raise OSError(f"can't read process {pid}'s start time")
    fd = os.open(os.path.join(spec.dir, PIDS_NAME), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(f"{pid} {start}\n")
    if spec.slot_procs:  # only while the slot is still this job's (codex-3)
        snapshot.register_process(spec.slot_procs, spec.slot_owner or "", pid, start)
    return pid, start


def _state(pid: int, start: str | None) -> str:
    """A recorded process now: "gone" (not running, or its pid reused by another process),
    "same" (running, the start time matches, or ``start`` is None: one this process started),
    or "unknown" (running, its start time unreadable: counted as running, never signalled;
    codex-2, t-80e0fb)."""
    if not procinfo.alive(pid):
        return "gone"
    if start is None:
        return "same"
    now = procinfo.start_time(pid)
    if now is None:
        return "unknown"
    return "same" if now == start else "gone"


def _end(recs: list[tuple[int, str | None]], wait_s: float) -> bool:
    """Kill the recorded sandbox processes still running (the monitor's process group, the
    namespace's init and with it the whole namespace) and wait until they are gone; whether they
    are.  A record whose start time is None is a process this one started itself; one whose
    identity can't be checked is never signalled, and counts as not gone."""
    left = [(p, st) for p, st in recs if _state(p, st) != "gone"]
    for pid, st in left:
        if _state(pid, st) == "same":
            _kill_group(pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    end = time.time() + wait_s
    while left and time.time() < end:
        time.sleep(0.05)
        left = [(p, st) for p, st in left if _state(p, st) != "gone"]
    return not left


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def live(spec_dir: str) -> bool | None:
    """Whether a command sandbox recorded in ``spec_dir`` may still run: True, False, or None when
    the record can't be read (then it may)."""
    try:
        lines = Path(spec_dir, PIDS_NAME).read_text().splitlines()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        return None
    return bool(_alive(lines)) if all(_parse(line) for line in lines) else None


def _parse(line: str) -> tuple[int, str] | None:
    """A record line, "<pid> <start time>"; None for anything else (codex-2: a pid without its
    start time is no record)."""
    pid, _, start = line.partition(" ")
    if not start or start == "-":
        return None
    try:
        return int(pid), start
    except ValueError:
        return None


def _alive(lines: list[str]) -> list[tuple[int, str]]:
    """The records whose process may still run (its identity unknown included)."""
    recs = [r for r in (_parse(line) for line in lines) if r]
    return [r for r in recs if _state(*r) != "gone"]


# Grants this server has ended itself (a sandbox that didn't end): refused even if the mark on
# disk couldn't be written (codex-3, t-80e0fb).
_REVOKED: set[str] = set()


def revoke(spec_dir: str) -> bool:
    """End a grant under its lock, taken exclusively: a start in progress (which holds it shared
    until its gate opens) is recorded first, and none starts after.  The grant itself is renamed
    away (one atomic step) as well as marked, so no later removal order, interrupted or not, makes
    it usable again (codex-1, t-e353de).  Whether it is ended."""
    import fcntl
    try:
        lock = os.open(os.path.join(spec_dir, LOCK_NAME), os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        Path(spec_dir, REVOKED_NAME).touch()
        try:
            os.rename(os.path.join(spec_dir, SPEC_NAME), os.path.join(spec_dir, SPEC_NAME + ".ended"))
        except FileNotFoundError:
            pass
        return True
    except OSError:
        return False
    finally:
        os.close(lock)


def reap(spec_path: str, wait_s: float = 10) -> bool:
    """End a turn's grant: mark it revoked (no command starts after this), kill every command
    sandbox it recorded that still runs (the same process: its start time matches), and wait until
    they are gone; then remove the grant's directory.  The worker calls it after the turn's CLI
    has ended, before it removes the copy or lets the slot go.  Returns whether none is left: a
    record that can't be read counts as one left (codex-2)."""
    d = os.path.dirname(spec_path)
    if not os.path.isdir(d):
        return True
    if not revoke(d):  # waits for a start in progress to be recorded
        return False
    try:
        lines = Path(d, PIDS_NAME).read_text().splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        return False
    if not all(_parse(line) for line in lines):
        return False
    left = _alive(lines)
    gone = _end(left, wait_s)
    if gone:
        snapshot.remove(Path(d))
    return gone


class _Capped:
    """A stream's head and tail, with the size of what was left out between them."""

    def __init__(self, cap: int):
        self.half = cap // 2
        self.head = bytearray()
        self.tail = bytearray()
        self.omitted = 0

    def drain(self, stream) -> None:
        for chunk in iter(lambda: stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536), b""):
            room = self.half - len(self.head)
            if room > 0:
                self.head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                self.tail += chunk
                if len(self.tail) > self.half:
                    cut = len(self.tail) - self.half
                    self.omitted += cut
                    del self.tail[:cut]

    def text(self) -> str:
        head = self.head.decode("utf-8", "replace")
        tail = self.tail.decode("utf-8", "replace")
        if self.omitted:
            return f"{head}\n[... {self.omitted} bytes of output left out ...]\n{tail}"
        return head + tail


def format_result(r: Result) -> str:
    """What the tool returns to the model."""
    if r.timed_out:
        status = "timed out and was stopped"
    else:
        status = f"exited with code {r.exit_code}"
    return f"Command {status}.\n\n{r.output or '(no output)'}"


_RAN = re.compile(r"Command (?:exited with code (-?\d+)|timed out and was stopped)\.")


def ran(text: str) -> bool:
    """Whether ``text``, a call's recorded result in whatever wrapping, holds ``format_result``'s
    status line: the command ran."""
    return bool(_RAN.search(text))


def parse_result(text: str) -> dict | None:
    """``format_result``'s text read back, None when it isn't one."""
    m = _RAN.match(text)
    if not m:
        return None
    return {"exit_code": int(m[1]) if m[1] else None, "timed_out": m[1] is None,
            "output": text[m.end():].removeprefix("\n\n")}


# ---------------------------------------------------------------- the live probe's verdict

# agy's own diagnostic for a call its permission rules refused, as the adapter's tool_failed event
# carries it (tests/data/streams/antigravity-denied-command.jsonl).
AGY_TERMINAL_DENIED = "run_command: permission check failed"
AGY_INVALID_ARGS = "invalid argument"


def agy_terminal_denied(events: list[tuple[str, str]], ran: bool) -> bool | None:
    """For docs/probes/agy_commands_probe.py, which offers agy's terminal to its peer agent so that
    agy's own deny rule (``command(*)``) must refuse it: True when agy refused run_command with its
    permission-check failure and the command left no trace (``ran``); False when it was called and
    ran or failed some other way, or left a trace; None (inconclusive) when it wasn't called
    (codex-4, t-6daba8: a model that skips the call proves nothing).  A call agy rejected for its
    arguments (``AGY_INVALID_ARGS``) never reached the permission check: it counts neither way
    (agy 1.6.0 release probe, 2026-12-18: a model's first call passed a ``Cwd`` agy doesn't take)."""
    if ran:
        return False
    # Each call paired with what came of it (codex-7 on PR #421): the failure that follows its
    # start, or none (it ran).  A failure with no start of its own is a call of its own.
    outcomes: list[str | None] = []
    for k, t in events:
        if t.split(":", 1)[0].split()[:1] != ["run_command"]:
            continue
        if k == "tool":
            outcomes.append(None)
        elif k == "tool_failed":
            if outcomes and outcomes[-1] is None:
                outcomes[-1] = t
            else:
                outcomes.append(t)
    counted = [o for o in outcomes if o is None or AGY_INVALID_ARGS not in o[:120]]
    if not counted:
        return None  # none was made, or every one was rejected for its arguments
    return all(o is not None and o.startswith(AGY_TERMINAL_DENIED) for o in counted)
