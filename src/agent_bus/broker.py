"""Commands for a reviewer whose own CLI can't confine them: agent-bus runs them (#17, t-ea190e).

Antigravity's ``--sandbox`` passes agy's whole environment to the commands it runs, leaves the host
``/tmp`` and every workspace directory writable, and leaves agy's own token, state and local
server reachable only behind that one sandbox (live probes, agy 1.5.27, 2026-12-11).  So an agy
review turn that may run commands doesn't run them itself: it calls the ``run_command`` tool of
the agent-bus MCP server agy already loads, and that server runs each one here, in agent-bus's
own bubblewrap sandbox, built by construction rather than by masking:

- **filesystem:** an allowlist, not the host root: the system directories (``/usr``, ``/bin``,
  ``/sbin``, ``/lib*``, ``/nix/store``), named ``/etc`` entries, the real directories on PATH and
  in the repo's ``review_path`` (none in, or holding, a path commands can't read), read-only;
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

import json
import os
import platform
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
from . import procinfo, snapshot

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


def unavailable() -> str | None:
    """Why this host can't run broker commands, or None: Linux on x86_64 or aarch64 (the seccomp
    filter's architectures), with bwrap on PATH."""
    if platform.system() != "Linux":
        return f"agent-bus runs Antigravity's commands only on Linux (this is {platform.system()})"
    if _arch() is None:
        return f"agent-bus's seccomp filter has no build for {platform.machine()}"
    if shutil.which("bwrap") is None:
        return "bwrap (bubblewrap) is not on agent-bus's PATH"
    return None


# ---------------------------------------------------------------- seccomp (classic BPF)

_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
_SOCKET_NR = {"x86_64": 41, "aarch64": 198}
_IO_URING_NRS = (425, 426, 427)  # io_uring_setup, _enter, _register: the same on both
_X32_BIT = 0x40000000
_AF_UNIX = 1
_RET_ALLOW = 0x7FFF0000
_RET_ERRNO = 0x00050000
_EPERM, _EACCES = 1, 13
_LD_W_ABS, _JEQ_K, _JGE_K, _RET_K = 0x20, 0x15, 0x35, 0x06


def _arch() -> str | None:
    m = platform.machine().lower()
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(m)


def seccomp_filter(arch: str) -> bytes:
    """The filter every broker command runs under: ``socket(AF_UNIX, ...)`` fails with EACCES
    (no pathname or abstract Unix socket can be opened, wherever one is), io_uring fails with
    EPERM (its socket operation would bypass the check), and so does any syscall of another ABI
    (i386 or x32 on x86_64, whose socketcall would too).  Everything else is allowed."""
    nr_socket = _SOCKET_NR[arch]
    deny, deny_unix = _RET_ERRNO | _EPERM, _RET_ERRNO | _EACCES
    # (code, jt, jf, k); jumps are relative to the next instruction.
    prog = [
        (_LD_W_ABS, 0, 0, 4),                          # 0: arch
        (_JEQ_K, 1, 0, _AUDIT_ARCH[arch]),             # 1: ours -> 3
        (_RET_K, 0, 0, deny),                          # 2
        (_LD_W_ABS, 0, 0, 0),                          # 3: nr
        (_JGE_K, 0, 1, _X32_BIT),                      # 4: x32 -> 5, else 6
        (_RET_K, 0, 0, deny),                          # 5
        (_JEQ_K, 0, 3, nr_socket),                     # 6: socket -> 7, else 10
        (_LD_W_ABS, 0, 0, 16),                         # 7: args[0], low 32 bits (little-endian)
        (_JEQ_K, 0, 5, _AF_UNIX),                      # 8: AF_UNIX -> 9, else 14 (allow)
        (_RET_K, 0, 0, deny_unix),                     # 9
        (_JEQ_K, 2, 0, _IO_URING_NRS[0]),              # 10 -> 13
        (_JEQ_K, 1, 0, _IO_URING_NRS[1]),              # 11 -> 13
        (_JEQ_K, 0, 1, _IO_URING_NRS[2]),              # 12 -> 13, else 14
        (_RET_K, 0, 0, deny),                          # 13
        (_RET_K, 0, 0, _RET_ALLOW),                    # 14
    ]
    return b"".join(struct.pack("=HBBI", *ins) for ins in prog)


# ---------------------------------------------------------------- the per-turn grant


@dataclass
class Spec:
    """One turn's grant: where its commands run and what they may read, and until when."""
    tag: str            # the turn's AGENT_BUS_PEER
    copy: str           # the writable copy of the head (real path), the commands' directory
    deadline: float     # epoch seconds: no command runs past it
    read_dirs: list[str] = field(default_factory=list)   # read-only: the job's read slot
    path_dirs: list[str] = field(default_factory=list)   # read-only: review_path directories
    slot: str | None = None   # the job's read slot, whose busy record gets each command
    dir: str = ""             # the spec's own directory (pids)


def write_spec(copy: str, tag: str, deadline: float, read_dirs: list[str] = (), path_dirs: list[str] = (),
               slot: str | None = None) -> str:
    """Write a turn's spec beside its copy (``<copy>.cmd/spec.json``, never inside it: the commands
    can write only the copy) and return its path.  Raises OSError if it can't."""
    d = Path(copy + ".cmd")
    d.mkdir(mode=0o700)
    data = {"version": 1, "tag": tag, "copy": copy, "deadline": deadline, "read_dirs": list(read_dirs),
            "path_dirs": list(path_dirs), "slot": slot}
    path = d / SPEC_NAME
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    return str(path)


class SpecError(Exception):
    pass


def load_spec(env: dict[str, str] | os._Environ | None = None, now: float | None = None) -> Spec:
    """The grant named by ``SPEC_ENV`` in ``env``, checked: a regular file of this user's, mode
    0600, in a directory of its own beside a copy under agent-bus's work root, whose tag is this
    process's ``AGENT_BUS_PEER`` and whose deadline hasn't passed.  Raises SpecError saying why not."""
    env = os.environ if env is None else env
    path = env.get(SPEC_ENV)
    if not path:
        raise SpecError("this turn may not run commands")
    tag = env.get("AGENT_BUS_PEER")
    if not tag:
        raise SpecError("run_command is only for a headless agent-bus reviewer")
    work = os.path.realpath(snapshot.work_root().parent)
    real = os.path.realpath(path)
    if real != os.path.abspath(path) or not _inside(real, work):
        raise SpecError("the command grant is not agent-bus's")
    try:
        st = os.lstat(real)
        dst = os.lstat(os.path.dirname(real))
    except OSError as e:
        raise SpecError(f"the command grant can't be read ({e.strerror})") from e
    uid = os.geteuid()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077
            or not stat.S_ISDIR(dst.st_mode) or dst.st_uid != uid or dst.st_mode & 0o077):
        raise SpecError("the command grant is not agent-bus's")
    try:
        data = json.loads(Path(real).read_text())
    except (OSError, ValueError) as e:
        raise SpecError("the command grant can't be read") from e
    if not isinstance(data, dict) or data.get("version") != 1:
        raise SpecError("the command grant is from another agent-bus version")
    copy, deadline = data.get("copy"), data.get("deadline")
    lists = [data.get("read_dirs") or [], data.get("path_dirs") or []]
    if (not isinstance(copy, str) or not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
            or not all(isinstance(x, list) and all(isinstance(p, str) and os.path.isabs(p) for p in x)
                       for x in lists)
            or not (data.get("slot") is None or isinstance(data.get("slot"), str))):
        raise SpecError("the command grant is malformed")
    if data.get("tag") != tag:
        raise SpecError("the command grant belongs to another turn")
    if os.path.dirname(real) != copy + ".cmd" or not _inside(copy, work) or not os.path.isdir(copy):
        raise SpecError("the command grant's copy is gone")
    if (time.time() if now is None else now) >= deadline - DEADLINE_MARGIN_S:
        raise SpecError("this turn's time for commands is up")
    return Spec(tag=tag, copy=copy, deadline=float(deadline), read_dirs=lists[0], path_dirs=lists[1],
                slot=data.get("slot"), dir=os.path.dirname(real))


def _inside(path: str, top: str) -> bool:
    return path == top or path.startswith(top.rstrip(os.sep) + os.sep)


# ---------------------------------------------------------------- the sandbox


def masked_paths(config: cfg.Config | None = None) -> list[str]:
    """Paths no bound directory may be in or hold: the credential stores, agent CLI homes and
    agent-bus's state and copies as ``peers.credential_paths`` lists them (every participant's),
    and the read slots."""
    from .peers import credential_paths, participant_envs
    also = participant_envs(config) if config is not None else ()
    return credential_paths(extra=(snapshot.slot_top(),), also=also)


def usable_dir(d: str, masked: list[str]) -> str | None:
    """``d``'s real location if a command may read it: an existing directory, not in or holding a
    masked path; else None."""
    real = os.path.realpath(d)
    if not os.path.isdir(real) or any(_inside(real, m) or _inside(m, real) for m in masked):
        return None
    return real


def bwrap_argv(spec: Spec, path: str, home: str, masked: list[str], seccomp_fd: int) -> list[str]:
    """The bwrap command line one command runs under (see the module docstring), before its
    ``sh -c``.  ``path``: the PATH it gets, whose directories are bound read-only where they
    aren't already (and usable)."""
    # The tmpfs mounts first: a bind under $HOME (a PATH directory, the copy) goes on top of it.
    argv = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--seccomp", str(seccomp_fd),
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", home]
    bound: list[str] = []

    def covered(p: str) -> bool:
        return any(_inside(p, b) for b in bound)

    def bind(src: str, dest: str | None = None, ro: bool = True) -> None:
        dest = dest or src
        if os.path.islink(src):
            argv.extend(["--symlink", os.readlink(src), dest])
        else:
            argv.extend(["--ro-bind" if ro else "--bind", src, dest])
            bound.append(dest)

    for d in SYSTEM_DIRS:
        if os.path.lexists(d):
            bind(d)
    for name in ETC_ENTRIES:
        p = os.path.join("/etc", name)
        if os.path.lexists(p):
            bind(p)
    for p in SYMLINKS:
        if os.path.islink(p):
            argv.extend(["--symlink", os.readlink(p), p])
    for d in [*path.split(os.pathsep), *spec.path_dirs]:
        if not os.path.isabs(d):
            continue
        real = usable_dir(d, masked)
        if real is not None and not covered(real):
            bind(real)
    for d in spec.read_dirs:
        if os.path.isdir(d):
            argv += ["--ro-bind", d, d]
    # The root itself (bwrap's tmpfs, holding the mount points) read-only: only the copy, /tmp and
    # $HOME are writable, and only the copy outlives the call.
    argv += ["--bind", spec.copy, spec.copy, "--remount-ro", "/", "--chdir", spec.copy]
    return argv


def command_env(spec: Spec, path: str, home: str) -> dict[str, str]:
    """The whole environment a command gets: no credential, no shell startup file."""
    env = {"PATH": path, "HOME": home, "TMPDIR": "/tmp", "TERM": "dumb", "AGENT_BUS_PEER": spec.tag,
           "GIT_TERMINAL_PROMPT": "0", "ZDOTDIR": "/nonexistent-agent-bus", "BASH_ENV": "", "ENV": "",
           "PAGER": "cat", "GIT_PAGER": "cat"}
    for k in ("LANG", "LC_ALL", "USER", "LOGNAME", "TZ"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def _shell() -> str:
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


def run(spec: Spec, command: str, timeout_s: float | None = None, config: cfg.Config | None = None) -> Result:
    """Run ``command`` with ``sh -c`` in ``spec``'s sandbox; its exit code and output (head and
    tail).  Raises SpecError when it can't run (no time left, no sandbox here)."""
    why = unavailable()
    if why:
        raise SpecError(why)
    left = spec.deadline - DEADLINE_MARGIN_S - time.time()
    limit = min(float(timeout_s or DEFAULT_TIMEOUT_S), MAX_TIMEOUT_S, left)
    if limit < 1:
        raise SpecError("this turn's time for commands is up")
    path = os.environ.get("PATH", "/usr/bin:/bin")
    home = os.path.expanduser("~")
    if not os.path.isabs(home):
        home = "/home/agent-bus"
    rfd, wfd = os.pipe()
    try:
        os.write(wfd, seccomp_filter(_arch()))
        os.close(wfd)
        wfd = -1
        argv = bwrap_argv(spec, path, home, masked_paths(config), rfd) + ["--", _shell(), "-c", command]
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=command_env(spec, path, home), pass_fds=(rfd,), start_new_session=True)
    finally:
        os.close(rfd)
        if wfd >= 0:
            os.close(wfd)
    _record(spec, proc.pid)
    out = _Capped(OUTPUT_CAP)
    reader = threading.Thread(target=out.drain, args=(proc.stdout,), daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        _kill_group(proc.pid)
        proc.wait()
    reader.join(timeout=5)
    return Result(exit_code=None if timed_out else proc.returncode, output=out.text(), timed_out=timed_out,
                  omitted=out.omitted)


def _record(spec: Spec, pid: int) -> None:
    """Note a command's sandbox (pid and start time) for ``reap``, and on the job's read slot so
    the slot stays taken while it lives (``snapshot.note_process``)."""
    line = f"{pid} {procinfo.start_time(pid) or '-'}\n"
    with open(os.path.join(spec.dir, PIDS_NAME), "a") as f:
        f.write(line)
    if spec.slot:
        try:
            k = int(os.path.basename(spec.slot))
            snapshot.note_process(snapshot.Slot(path=spec.slot, fd=-1, k=k), pid)
        except (ValueError, OSError):
            pass


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def reap(spec_path: str, wait_s: float = 10) -> bool:
    """Kill every command sandbox a turn's spec recorded that still runs (the same process: its
    start time matches), and wait until they are gone; then remove the spec's directory.  The
    worker calls it after the turn's CLI has ended, before it removes the copy.  Returns whether
    none is left."""
    d = os.path.dirname(spec_path)
    try:
        lines = Path(d, PIDS_NAME).read_text().splitlines()
    except OSError:
        lines = []
    live = []
    for line in lines:
        pid, _, start = line.partition(" ")
        try:
            n = int(pid)
        except ValueError:
            continue
        if procinfo.alive(n) and (start == "-" or procinfo.start_time(n) == start):
            _kill_group(n)
            try:
                os.kill(n, signal.SIGKILL)
            except OSError:
                pass
            live.append((n, start))
    end = time.time() + wait_s
    while live and time.time() < end:
        live = [(n, s) for n, s in live if procinfo.alive(n) and (s == "-" or procinfo.start_time(n) == s)]
        if live:
            time.sleep(0.05)
    if not live:
        snapshot.remove(Path(d))
    return not live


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
