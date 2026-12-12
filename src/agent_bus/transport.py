"""The pipe to another machine's `agent-bus remote-turn` (#18; agreed on agent-bus threads
t-2f0477 P5 and t-77e421 P2).

A ``Transport`` turns a ``config.Host`` into the argv of a one-shot child process whose stdin
and stdout are the pipe: JSON lines out (the request, then heartbeats or a cancel), JSON lines
back (``remote.py`` has the protocol).  Two ship:

- ``SshTransport``: OpenSSH, with no PTY and no forwarding.  The command line holds only the
  machine to reach and the remote executable, never anything of a thread's: the request goes
  down stdin.  No ssh config file is read (``-F /dev/null``), so nothing ambient (a ``SendEnv``,
  another ``IdentityFile``, a shared ``ControlPath`` connection, a ``ProxyCommand``) takes part,
  and a host's ``ssh_args`` are limited to options that can't turn a pinned one back on
  (``config.check_ssh_args``): a short flag such as ``-A`` would override ``-o ForwardAgent=no``.
- ``SubprocessTransport``: a local argv from the host entry (tests; another account on the
  same machine).

The other machine is outside the trust boundary, so a ``Channel`` bounds everything it takes
from it (a line, what waits unread, its stderr) and never blocks on it without a time limit.

Nothing here is Linux-only: the remote side runs on macOS too.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from typing import Callable

from .config import Host

# The longest line taken from the remote: a result holds the peer's whole reply.
MAX_LINE = 4 * 1024 * 1024
# How much may wait unread before the reader stops taking more from the pipe (the remote then
# blocks on its own write): one full line more than this, at most.
MAX_QUEUED = 8 * 1024 * 1024
STDERR_LINE = 500
STDERR_LINES = 20
# ssh's own exit status for a connection or authentication failure.
SSH_FAILED = 255
EOF = object()

SSH_OPTIONS = (
    "-F", "/dev/null",                      # no ssh_config, the user's or the system's
    "-T",                                   # no PTY: one would merge stderr in and mangle lines
    "-o", "BatchMode=yes",                  # never a password or passphrase prompt
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-o", "ClearAllForwardings=yes",        # no port forwarding
    "-o", "ForwardAgent=no",                # the remote never gets the owner's agent
    "-o", "ForwardX11=no",
    "-o", "PermitLocalCommand=no",
    "-o", "RequestTTY=no",
    "-o", "ControlMaster=no",               # its own connection, never a shared one
    "-o", "ControlPath=none",
)


class TransportError(Exception):
    """The pipe couldn't be opened at all (no ssh on this machine, a command that isn't there)."""


class Transport:
    name = ""

    def argv(self, host: Host) -> list[str]:
        raise NotImplementedError

    def open(self, host: Host) -> "Channel":
        argv = self.argv(host)
        try:
            # Unbuffered: the channel reads and writes the descriptors itself, with time limits.
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True, cwd="/", bufsize=0)
        except OSError as e:
            raise TransportError(f"could not start {argv[0]}: {e}") from e
        return Channel(proc, self.name)


class SshTransport(Transport):
    name = "ssh"

    def argv(self, host: Host) -> list[str]:
        ssh = shutil.which("ssh")
        if ssh is None:
            raise TransportError("`ssh` isn't on PATH on this machine")
        argv = [ssh, *SSH_OPTIONS]
        if host.identity_file:
            # Only the dedicated key, never whatever an agent holds.  ssh skips an identity file
            # it can't read and falls back to the user's default keys, so a missing one stops here.
            key = os.path.expanduser(host.identity_file)
            if not os.path.isabs(key) or not os.path.isfile(key) or not os.access(key, os.R_OK):
                raise TransportError(f"hosts.{host.alias}.identity_file ({host.identity_file}) isn't an absolute "
                                     "path to a readable file on this machine")
            argv += ["-i", key, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none"]
        argv += list(host.ssh_args)  # validated: config.check_ssh_args
        # After `--` nothing is an option: the target (validated as [user@]host) and the remote
        # command, which the remote shell parses (validated as a plain path, see config._REMOTE_EXE).
        return [*argv, "--", str(host.target), host.agent_bus, "remote-turn"]


class SubprocessTransport(Transport):
    name = "subprocess"

    def argv(self, host: Host) -> list[str]:
        return list(host.command)


TRANSPORTS: dict[str, type[Transport]] = {"ssh": SshTransport, "subprocess": SubprocessTransport}


def for_host(host: Host) -> Transport:
    return TRANSPORTS[host.transport]()


class Channel:
    """One open pipe.  Lines from the remote are read on a thread into a bounded buffer, so the
    caller can wait for one with a timeout and keep its own clock (heartbeats, the deadline, a
    cancel).  ``broken`` says why the stream stopped being usable, if it did: a line over
    MAX_LINE, bytes after the last newline, or a read error.  Then ``get`` gives EOF and
    nothing read after that point is handed over."""

    def __init__(self, proc: subprocess.Popen, transport: str):
        self.proc = proc
        self.transport = transport
        self.stderr_tail: list[str] = []
        self.broken: str | None = None
        self._lines: deque = deque()
        self._queued = 0
        self._cond = threading.Condition()
        self._closing = threading.Event()
        self._write_lock = threading.Lock()
        self._write_dead = False
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        self._in = proc.stdin.fileno()
        os.set_blocking(self._in, False)
        self._threads = [threading.Thread(target=self._read, daemon=True),
                         threading.Thread(target=self._read_stderr, daemon=True)]
        for t in self._threads:
            t.start()

    # ---- reading

    def _put(self, item) -> bool:
        """Queue one line (or EOF), waiting while too much is unread; False once closing."""
        with self._cond:
            while item is not EOF and self._queued > MAX_QUEUED and not self._closing.is_set():
                self._cond.wait(0.25)
            if self._closing.is_set() and item is not EOF:
                return False
            self._lines.append(item)
            if item is not EOF:
                self._queued += len(item)
            self._cond.notify_all()
            return True

    def _read(self) -> None:
        fd = self.proc.stdout.fileno()  # type: ignore[union-attr]
        buf = bytearray()
        try:
            while not self._closing.is_set():
                chunk = os.read(fd, 65536)
                if not chunk:
                    if buf:
                        self.broken = "ended in the middle of a line"
                    break
                buf += chunk
                while True:
                    cut = buf.find(b"\n")
                    if cut < 0:
                        break
                    if cut > MAX_LINE:
                        self.broken = "sent a line over the size limit"
                        break
                    line = bytes(buf[:cut + 1])
                    del buf[:cut + 1]
                    if not self._put(line):
                        return
                if self.broken is None and len(buf) > MAX_LINE:
                    self.broken = "sent a line over the size limit"  # never buffered whole
                if self.broken:
                    break
        except (OSError, ValueError):
            if not self._closing.is_set():
                self.broken = self.broken or "couldn't be read from"
        self._put(EOF)

    def _read_stderr(self) -> None:
        fd = self.proc.stderr.fileno()  # type: ignore[union-attr]
        line = bytearray()
        skipping = False  # past STDERR_LINE in a line: drop the rest of it

        def keep() -> None:
            if line:
                self.stderr_tail.append(line.decode("utf-8", "replace").rstrip())
                del self.stderr_tail[:-STDERR_LINES]
            line.clear()

        try:
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                for part in chunk.splitlines(keepends=True):
                    if not skipping:
                        line += part[:STDERR_LINE - len(line)]
                        skipping = len(line) >= STDERR_LINE
                    if part.endswith((b"\n", b"\r")):
                        keep()
                        skipping = False
        except (OSError, ValueError):
            pass
        keep()

    def get(self, timeout: float):
        """The next line (bytes, newline-terminated), ``EOF`` once the remote closed its side or
        the stream broke, or None on timeout."""
        end = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not self._lines:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
            item = self._lines[0]
            if item is EOF:
                return EOF  # stays: every later get says so too
            self._lines.popleft()
            self._queued -= len(item)
            self._cond.notify_all()
            return item

    # ---- writing

    def send(self, obj: dict, timeout: float = 5.0, cancelled: Callable[[], bool] | None = None) -> bool:
        """Write one JSON line within ``timeout`` seconds; False when it couldn't be written
        whole (the pipe is gone, the remote isn't reading, or ``cancelled`` said stop).  After a
        partial write the pipe can't carry another frame, so every later send fails too."""
        data = memoryview((json.dumps(obj, separators=(",", ":")) + "\n").encode())
        end = time.monotonic() + max(0.0, timeout)
        with self._write_lock:
            if self._write_dead:
                return False
            sent = 0
            try:
                while sent < len(data):
                    if cancelled is not None and cancelled():
                        break
                    left = end - time.monotonic()
                    if left <= 0:
                        break
                    _, ready, _ = select.select([], [self._in], [], min(left, 0.25))
                    if not ready:
                        continue
                    try:
                        sent += os.write(self._in, data[sent:sent + 65536])
                    except BlockingIOError:
                        continue
            except (OSError, ValueError):
                self._write_dead = True
                return False
            if sent < len(data):
                self._write_dead = True  # half a frame (or none in time): nothing more can follow
                return False
            return True

    def end_input(self) -> None:
        """Close our side of the pipe: the remote sees EOF on its stdin."""
        with self._write_lock:
            self._write_dead = True
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except (OSError, ValueError):
                pass

    def close(self, grace: float = 5.0) -> int | None:
        """Close our side (the remote sees EOF and ends its turn), wait up to ``grace`` seconds,
        then end the child's process group.  Returns its exit status, if it has one."""
        self.end_input()
        try:
            self.proc.wait(max(0.0, grace))
        except subprocess.TimeoutExpired:
            self.kill()
        # The child is gone: its pipes are at EOF once what it wrote is read, so let the
        # readers finish (a queue that is full is no longer waited on).
        self._closing.set()
        with self._cond:
            self._cond.notify_all()
        for t in self._threads:
            t.join(1.0)
        for f in (self.proc.stdout, self.proc.stderr):
            try:
                if f is not None:
                    f.close()
            except (OSError, ValueError):
                pass
        return self.proc.returncode

    def kill(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.proc.pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                break
            try:
                self.proc.wait(2.0)
                break
            except subprocess.TimeoutExpired:
                continue
        deadline = time.monotonic() + 2.0
        while self.proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
