"""Search of a review's pinned head for a reviewer whose CLI offers no search tool (t-29d3ba, P2).

agy never offers its own search tools to the custom agent a peer turn runs as (live probes, agy
1.5.13, 1.5.21 and 1.6.1: #232), so an Antigravity reviewer in a read-only turn has ``read_file``
and the names agent-bus searched for it beforehand (``usages.py``), which keep missing some
(#433).  ``search_head`` is the one tool of the agent-bus MCP server such a turn loads: a search
of the tracked files of the head commit under review, read from git's objects and nowhere else.

- **Two modes.**  ``grep``: lines holding a literal, case-sensitive text (path, line, text).
  ``files``: tracked paths holding a literal text.  ``path`` limits either to one file or
  directory, by its path from the repository's root.  No regular expressions, globs, context
  lines or directory listings.
- **Objects only.**  A fixed argv: ``git --git-dir=<the grant's git directory> ... grep -F -n -I
  --no-textconv -e <query> <commit> -- :(literal)<path>`` and ``ls-tree -r -z <commit> --
  :(literal)<path>``, run from
  ``/`` as a bare repository, so there is no work tree: an uncommitted file, the index and
  anything outside the repository aren't there to be read.  The git directory is the grant's
  own (``write_grant``), empty but for an alternate naming the store's objects: the store's
  config, its ``info/attributes``, its refs (replacement refs included) and its hooks aren't
  there either (codex-3 on PR #437).  Attributes come from the commit
  itself (``--attr-source``), never from a ``.gitattributes`` on disk.  A symlink or a submodule
  entry is skipped, never followed.  Replacement objects, textconv filters, pagers, prompts and
  lazy fetches are off, and git's environment is built here, not inherited.
- **Refused:** an empty query, or one with a NUL or a line break (``-F`` would read each line as a
  pattern of its own); a ``path`` that is absolute, has a ``..`` part, a NUL or a line break, or
  starts with ``:`` (pathspec magic is the server's to write).
- **Caps:** ``MAX_HITS`` results, ``MAX_OUTPUT`` bytes of them, ``TIMEOUT_S`` a call and
  ``MAX_CALLS`` calls a turn.  A result says ``complete`` or ``truncated``; a timeout or a failure
  is an error, never an empty result.
- **The grant.**  The worker writes one per turn (``write_grant``): a 0600 file in a directory of
  its own under agent-bus's work root, holding the object store, the full commit id, the turn's
  tag and its deadline, the worker that owns it (pid and start time: once that process is gone
  the grant is no grant, codex-4) and the MCP executable the launch was checked with (real path
  and SHA-256: another file there is no grant either, codex-1).  The server's environment names it (``SPEC_ENV``); every call reads and
  checks it again (``load_grant``), a search still running when it is revoked is stopped, and
  one that finished meanwhile is thrown away.  The repository and the commit are never
  arguments.  No grant is made for a partial clone (``unavailable``): git would fetch a missing
  blob from its remote.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import select
import signal
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import procinfo, snapshot

# The variable a search turn's CLI environment names its grant in (worker -> agy -> server).
SPEC_ENV = "AGENT_BUS_SEARCH"
# The worker's work root, named beside it (as broker.WORK_ENV: the same variable).
WORK_ENV = "AGENT_BUS_WORK_ROOT"
SPEC_NAME = "spec.json"
REVOKED_NAME = "revoked"
CALLS_NAME = "calls"
PIDS_NAME = "pids"
GIT_NAME = "git"  # the grant's own git directory
DIR_PREFIX = "search-"
# A grant being written, before it is renamed into place: ".new-search-<writer's pid>-<random>".
NEW_PREFIX = ".new-search-"
TOOL = "search_head"
# The feature an agent-bus build's `self-host-info` names when its MCP server has the tool
# (headbuild.FEATURES): agy starts the installed build's server, not the worker's.
FEATURE = "agy_search"

MODES = ("grep", "files")
DEFAULT_HITS = 100
MAX_HITS = 200
MAX_OUTPUT = 32 * 1024
TIMEOUT_S = 5
MAX_CALLS = 20
MAX_QUERY = 512    # bytes
MAX_PATH = 1024    # bytes
MAX_TEXT = 400     # characters of one hit's line
MAX_RAW = 8_000_000  # bytes of git's output read at most
# Kept back from the turn's end, so a search never outlives the turn's own time limit.
DEADLINE_MARGIN_S = 2
POLL_S = 0.1

_HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class GrantError(Exception):
    """The turn has no usable grant (none, another turn's, revoked, out of time)."""


class Refused(Exception):
    """An argument the tool doesn't take."""


class Failed(Exception):
    """The search didn't finish: ``code`` says how."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Grant:
    tag: str        # the turn's AGENT_BUS_PEER
    git_dir: str    # the git directory searched: the grant's own, its objects the store's
    head: str       # the full id of the commit searched
    deadline: float  # epoch seconds: no search runs past it
    dir: str = ""   # the grant's own directory
    owner: tuple[int, str] | None = None  # the worker that wrote it: pid and start time


def work_top() -> str:
    """The real location of the directory every bus database's work roots are in."""
    return os.path.realpath(snapshot.work_root().parent)


def git_dir(repo: str) -> str | None:
    """The absolute git directory of ``repo``'s object store (a git repository or worktree, a
    colocated jj one, or a jj one's backing store), resolved once by the worker; None if it can't
    be."""
    env = snapshot._git_env(repo)
    if env is None:
        return None
    try:
        out = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=repo, env=env, capture_output=True,
                             text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    d = out.stdout.strip()
    return os.path.realpath(d) if out.returncode == 0 and os.path.isabs(d) and os.path.isdir(d) else None


def has_commit(store: str, head: str) -> bool:
    """Whether ``head`` is a full commit id that ``store`` holds."""
    if not _HEX.fullmatch(head or ""):
        return False
    try:
        out = subprocess.run([*_git(store), "cat-file", "-e", f"{head}^{{commit}}"], cwd="/", env=_env(),
                             capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def unavailable(repo: str, head: str) -> tuple[str | None, str | None]:
    """(the object store, None) when ``head`` of ``repo`` can be searched, else (None, why not):
    a partial clone (git grep fetches a missing blob from its remote, whatever GIT_NO_LAZY_FETCH
    says), a store that can't be found, or a head it doesn't hold."""
    if not repo or not os.path.isdir(repo):
        return None, "the review's repository isn't on this machine"
    if snapshot.partial_clone(repo):
        return None, "the repository may be a partial clone, whose missing files git would fetch"
    store = git_dir(repo)
    if store is None:
        return None, "the repository's git store can't be found"
    if not has_commit(store, head):
        return None, "the head commit isn't in the repository's git store"
    return store, None


def objects_dir(store: str) -> str:
    """The absolute directory ``store``'s objects are in (a worktree's are its main
    repository's).  Raises OSError if git can't say, or the path couldn't be an alternate."""
    try:
        out = subprocess.run([*_git(store), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
                             cwd="/", env=_env(), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OSError("the git store's objects can't be found") from e
    d = out.stdout.rstrip("\n")
    if out.returncode != 0 or not os.path.isabs(d) or not os.path.isdir(d) or "\n" in d or d.startswith(('"', "#")):
        raise OSError("the git store's objects can't be found")
    return os.path.realpath(d)


def exe_identity(path: str) -> tuple[str, str] | None:
    """(real path, SHA-256) of the executable at ``path`` as it is now, read whole each time;
    None if it can't be read."""
    real = os.path.realpath(path)
    h = hashlib.sha256()
    try:
        with open(real, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    except OSError:
        return None
    return real, h.hexdigest()


MAX_LINKS = 40


def _users(p: str, st: os.stat_result) -> str | None:
    """Why the user agent-bus runs as could change what ``p`` (not a link's target: ``st`` is its
    lstat) names, or None: it is their own (its mode is theirs to change), or one they may write
    to (for a directory: replace, rename or unlink in it)."""
    if st.st_uid == os.geteuid():
        return f"{p} belongs to the user agent-bus runs as"
    if not stat.S_ISLNK(st.st_mode) and os.access(p, os.W_OK):
        return f"{p} is writable by the user agent-bus runs as"
    return None


def _replaceable(path: str, links: int = 0) -> str | None:
    """Why this user's processes could change which file the absolute ``path`` leads to, as the
    system looks it up, or None.  The path is walked as written, part by part (codex-1 on PR
    #437, third round): every directory on the way, every link met and the directory that holds
    it, and each link's own target walked the same way, down to the file itself, must be neither
    the user's nor writable by them.  Looking only at where the path ends up would miss a link or
    a directory of the user's on the way there, which can lead somewhere else by the time the
    file is started."""
    if not os.path.isabs(path):
        return f"{path} isn't an absolute path"
    cur = "/"
    try:
        why = _users(cur, os.lstat(cur))
        if why:
            return why
        parts = [c for c in path.split("/") if c and c != "."]
        for i, name in enumerate(parts):
            if name == "..":  # ``cur`` holds no link, so its parent is the one above it
                cur = os.path.dirname(cur)
                continue
            p = os.path.join(cur, name)
            st = os.lstat(p)
            why = _users(p, st)
            if why:
                return why
            if stat.S_ISLNK(st.st_mode):
                if links >= MAX_LINKS:
                    return f"{path} goes through too many links"
                target = os.readlink(p)
                return _replaceable(os.path.join(cur, target, *parts[i + 1:]), links + 1)
            cur = p
    except OSError as e:
        return f"{path} can't be followed ({e.strerror})"
    return None


def unbound(path: str) -> str | None:
    """Why a launch of the executable at ``path`` can't be bound to the bytes the gate hashed
    (codex-1 on PR #437, second round), or None when it can.  agy starts the server some time
    after it is checked, and nothing the server does itself can show which file was started; so
    a search launch is admitted only where nothing this user runs can change what the path
    names between the check and the start: the resolved file and every directory above it are
    neither the user's own nor writable by them (a read-only store such as /nix/store), and the
    same holds for the interpreter its ``#!`` line names, which must be an absolute path, never
    one looked up on PATH (``env``), and whose path is checked as written: each directory and
    each link on the way to it (``_replaceable``).  Copying the checked bytes somewhere private instead would
    bind the file but not what it runs: an installed agent-bus is a wrapper around an
    interpreter and its packages, which stay where they were."""
    if not os.path.isabs(path) or os.path.realpath(path) != path:
        return f"{path} isn't a resolved absolute path"
    why = _replaceable(path)
    if why:
        return why
    try:
        with open(path, "rb") as f:
            first = f.readline(4096)
    except OSError as e:
        return f"{path} can't be read ({e.strerror})"
    if first.startswith(b"#!"):
        words = first[2:].decode("utf-8", "replace").split()
        if not words or not os.path.isabs(words[0]):
            return f"{path} doesn't name its interpreter by an absolute path"
        if os.path.basename(words[0]) == "env":
            return f"{path} finds its interpreter on PATH ({' '.join(words[:2])})"
        # The interpreter's path as the system will follow it when the file is started: every
        # part of it, links included, not only the file it ends at.
        return _replaceable(words[0])
    return None


def _owner_alive(owner: tuple[int, str] | None) -> bool:
    """Whether the worker that wrote a grant still runs (the same process: its start time)."""
    return bool(owner) and procinfo.alive(owner[0]) and procinfo.start_time(owner[0]) == owner[1]


def write_grant(thread_id: str, tag: str, store: str, head: str, deadline: float,
                server: tuple[str, str] | None = None, owner: int | None = None) -> str:
    """Write a turn's grant (``<work root>/<thread>/search-<random>/spec.json``: the directory
    0700, the file 0600 and new, published whole by one rename) and return its path.  Beside it goes the git directory the
    searches run in (``GIT_NAME``): a bare one of the grant's own with no config, attributes,
    refs or hooks of the store's, whose objects are the store's by an alternate.  ``server``:
    (real path, SHA-256) of the MCP executable the launch was checked with, which must still be
    what is there on every call.  ``owner``: the process the grant lives with (this one).
    Raises OSError if it can't."""
    if not _HEX.fullmatch(head) or not os.path.isabs(store):
        raise OSError("the search grant needs a full commit id and an absolute git directory")
    objects = objects_dir(store)

    def fill(tmp: Path) -> dict:
        g = tmp / GIT_NAME
        (g / "objects" / "info").mkdir(parents=True, mode=0o700)
        (g / "refs").mkdir(mode=0o700)
        sha256 = len(head) == 64
        _write(g / "HEAD", "ref: refs/heads/none\n")
        _write(g / "config", f"[core]\n\trepositoryformatversion = {1 if sha256 else 0}\n\tbare = true\n"
               + ("[extensions]\n\tobjectformat = sha256\n" if sha256 else ""))
        _write(g / "objects" / "info" / "alternates", objects + "\n")
        return {"git_dir": store, "objects": objects, "head": head}
    return publish(thread_id, DIR_PREFIX, "search", fill, tag, deadline, server, owner)


def publish(thread_id: str, prefix: str, what: str, fill, tag: str, deadline: float,
            server: tuple[str, str] | None, owner: int | None = None) -> str:
    """Write a grant of the kind ``prefix`` names (``what`` in its messages; openpage.py has
    another) whole, and return its spec's path: ``fill(directory)`` puts its own files in and gives
    its own part of the spec.  Raises OSError if it can't."""
    pid = os.getpid() if owner is None else owner
    start = procinfo.start_time(pid)
    if not start:
        raise OSError(f"the {what} grant's owner can't be identified")
    top = snapshot.work_root() / thread_id
    top.mkdir(parents=True, exist_ok=True, mode=0o700)
    top = Path(os.path.realpath(top))  # as ``load_grant`` wants it named: through no link (macOS's /var)
    # Built whole under a name no sweep takes for a grant, then renamed into place (codex-6 on
    # PR #437): a grant directory is never seen without its finished spec.
    token = secrets.token_hex(8)
    tmp = top / f".new-{prefix}{pid}-{token}"
    d = top / (prefix + token)
    tmp.mkdir(mode=0o700)
    try:
        spec = fill(tmp)
        _write(tmp / SPEC_NAME, json.dumps({"version": 1, "tag": tag, **spec, "deadline": deadline,
                                            "owner": [pid, start], "server": list(server) if server else None}))
        os.rename(tmp, d)
    except BaseException:
        snapshot.remove(tmp)
        raise
    _sync_dir(top)
    path = d / SPEC_NAME
    # Still in place, whole and not ended, now that it has its final name.
    if not path.is_file() or os.path.lexists(d / REVOKED_NAME):
        raise OSError(f"the {what} grant was ended while it was written")
    return str(path)


def _write(path: Path, text: str) -> None:
    """A new 0600 file with ``text``, on disk before it is closed."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _sync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def load_grant(env: dict[str, str] | os._Environ | None = None, now: float | None = None) -> Grant:
    """The grant named by ``SPEC_ENV`` in ``env``, checked: a regular file of this user's, mode
    0600, in a 0700 directory of its own under a thread's directory of agent-bus's work root
    (``WORK_ENV``, as the worker names it, else this process's), whose tag is this process's
    ``AGENT_BUS_PEER``, which the worker hasn't revoked and whose deadline hasn't passed.  Raises
    GrantError saying why not."""
    data, d, owner = read_spec(env, SPEC_ENV, DIR_PREFIX, "search", TOOL, now)
    store, head = data.get("git_dir"), data.get("head")
    if not isinstance(store, str) or not os.path.isabs(store) or not isinstance(head, str) or not _HEX.fullmatch(head):
        raise GrantError("the search grant is malformed")
    private = os.path.join(d, GIT_NAME)
    if not os.path.isdir(store) or not os.path.isdir(private) or os.path.islink(private):
        raise GrantError("the search grant's git store is gone")
    return Grant(tag=data["tag"], git_dir=private, head=head, deadline=float(data["deadline"]), dir=d, owner=owner)


def read_spec(env: dict[str, str] | os._Environ | None, spec_env: str, prefix: str, what: str, tool: str,
              now: float | None = None) -> tuple[dict, str, tuple[int, str]]:
    """(the spec, its directory, its owner) of the grant of the kind ``prefix`` that ``spec_env``
    names in ``env``, with every check ``load_grant`` names but those of its own part.  ``what``
    and ``tool``: the grant and the tool in the messages.  Raises GrantError saying why not."""
    env = os.environ if env is None else env
    path = env.get(spec_env)
    if not path:
        raise GrantError(f"this turn has no {what} grant")
    tag = env.get("AGENT_BUS_PEER")
    if not tag:
        raise GrantError(f"{tool} is only for a headless agent-bus {'reviewer' if tool == TOOL else 'peer'}")
    work = env.get(WORK_ENV) or work_top()
    real = os.path.realpath(path)
    d = os.path.dirname(real)
    # <work top>/<bus>/<thread>/search-<random>/spec.json, the work top named as snapshot.work_root names it.
    if (not os.path.isabs(work) or not os.path.basename(os.path.realpath(work)).endswith("-work")
            or real != os.path.abspath(path) or os.path.basename(real) != SPEC_NAME
            or not os.path.basename(d).startswith(prefix)
            or os.path.dirname(os.path.dirname(os.path.dirname(d))) != os.path.realpath(work)):
        raise GrantError(f"the {what} grant is not agent-bus's")
    if os.path.lexists(os.path.join(d, REVOKED_NAME)):
        raise GrantError(f"this turn's {what} grant has ended")
    try:
        st = os.lstat(real)
        dst = os.lstat(d)
    except OSError as e:
        raise GrantError(f"the {what} grant can't be read ({e.strerror})") from e
    uid = os.geteuid()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077
            or not stat.S_ISDIR(dst.st_mode) or dst.st_uid != uid or dst.st_mode & 0o077):
        raise GrantError(f"the {what} grant is not agent-bus's")
    try:
        data = json.loads(Path(real).read_text())
    except (OSError, ValueError) as e:
        raise GrantError(f"the {what} grant can't be read") from e
    if not isinstance(data, dict) or data.get("version") != 1:
        raise GrantError(f"the {what} grant is from another agent-bus version")
    deadline, owner, server = data.get("deadline"), data.get("owner"), data.get("server")
    if (not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
            or not (isinstance(owner, list) and len(owner) == 2 and isinstance(owner[0], int)
                    and not isinstance(owner[0], bool) and isinstance(owner[1], str) and owner[1])
            or not (server is None or (isinstance(server, list) and len(server) == 2
                                       and all(isinstance(x, str) and x for x in server)))):
        raise GrantError(f"the {what} grant is malformed")
    if data.get("tag") != tag:
        raise GrantError(f"the {what} grant belongs to another turn")
    if os.path.lexists(os.path.join(d, REVOKED_NAME)):  # revoked while it was read
        raise GrantError(f"this turn's {what} grant has ended")
    # The grant lives with the worker that wrote it: one that died never revoked it (codex-4).
    if not _owner_alive((owner[0], owner[1])):
        raise GrantError(f"this turn's {what} grant has ended (its worker is gone)")
    # The executable the launch was checked with must still be what is there (codex-1): a
    # replaced one was never checked, whichever build is asking.
    if server is not None and exe_identity(server[0]) != (server[0], server[1]):
        raise GrantError("the agent-bus MCP server changed since this turn's launch was checked")
    if (time.time() if now is None else now) >= deadline - DEADLINE_MARGIN_S:
        raise GrantError(f"this turn's time for {'searches' if tool == TOOL else 'pages'} is up")
    return data, d, (owner[0], owner[1])


def revoked(grant: Grant) -> bool:
    """Whether ``grant`` has been ended since it was loaded (marked, renamed away or removed),
    or its worker has gone."""
    return (os.path.lexists(os.path.join(grant.dir, REVOKED_NAME))
            or not os.path.isfile(os.path.join(grant.dir, SPEC_NAME))
            or (grant.owner is not None and not _owner_alive(grant.owner)))


def sweep(prefix: str = DIR_PREFIX) -> list[str]:
    """End the grants a dead worker left behind (codex-4): every grant directory under the work
    root (of the kind ``prefix`` names) whose owner no longer runs, or can't be read, is revoked
    as the worker would have (``revoke``: marked, its recorded searches killed, removed).  A live
    worker's is left alone.
    The directories ended."""
    ended = []
    top = snapshot.work_root()
    if not top.is_dir():
        return ended
    for d in top.glob(f"*/{prefix}*"):
        if d.is_symlink() or not d.is_dir():
            continue
        try:
            owner = json.loads((d / SPEC_NAME).read_text()).get("owner")
            alive = (isinstance(owner, list) and len(owner) == 2 and isinstance(owner[0], int)
                     and isinstance(owner[1], str) and _owner_alive((owner[0], owner[1])))
        except (OSError, ValueError, AttributeError):
            alive = False  # no readable grant: ended already, or never whole
        if not alive and revoke(str(d / SPEC_NAME), prefix=prefix):
            ended.append(str(d))
    # What a writer that died left unfinished (never a grant: no call could name it).
    new = f".new-{prefix}"
    for d in top.glob(f"*/{new}*"):
        pid = d.name[len(new):].split("-", 1)[0]
        if not d.is_symlink() and d.is_dir() and not (pid.isdigit() and procinfo.alive(int(pid))):
            snapshot.remove(d)
    return ended


def _record(grant: Grant, pid: int) -> None:
    """Note a search's git process (pid and start time) beside the grant, for ``revoke``.  One
    that can't be noted still ends with its search."""
    try:
        start = procinfo.start_time(pid)
        fd = os.open(os.path.join(grant.dir, PIDS_NAME), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(f"{pid} {start or '-'}\n")
    except OSError:
        pass


def _stop(d: str, wait_s: float) -> bool:
    """Kill the searches recorded in grant directory ``d`` that still run (the same process: its
    start time matches) and wait until they are gone; whether none is left."""
    try:
        lines = Path(d, PIDS_NAME).read_text().splitlines()
    except FileNotFoundError:
        return True
    except (OSError, UnicodeError):
        return False
    left = []
    for line in lines:
        pid, _, start = line.partition(" ")
        if not pid.isdigit() or not start or start == "-":
            continue  # never signalled without its identity; its own server stops it
        if procinfo.alive(int(pid)) and procinfo.start_time(int(pid)) == start:
            left.append((int(pid), start))
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except OSError:
                pass
    end = time.time() + wait_s
    while left and time.time() < end:
        time.sleep(0.02)
        left = [(p, st) for p, st in left if procinfo.alive(p) and procinfo.start_time(p) == st]
    return not left


def revoke(spec_path: str, wait_s: float = 5, prefix: str = DIR_PREFIX) -> bool:
    """End a turn's grant: mark it (no call passes ``load_grant`` after this, and a running
    search stops at its next look), rename the grant away, kill the searches it recorded that
    still run (their server may be gone), then remove its directory.  The worker calls it once
    the turn's CLI has ended.  Whether it is ended."""
    d = os.path.dirname(spec_path)
    if not os.path.basename(d).startswith(prefix) or os.path.islink(d) or not os.path.isdir(d):
        return not os.path.lexists(d)
    try:
        fd = os.open(os.path.join(d, REVOKED_NAME), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    except OSError:
        return False
    try:
        os.rename(os.path.join(d, SPEC_NAME), os.path.join(d, SPEC_NAME + ".ended"))
    except FileNotFoundError:
        pass
    except OSError:
        return False
    if not _stop(d, wait_s):
        return False  # kept, marked: a later sweep of the thread's work removes it
    snapshot.remove(Path(d))
    return True


def take_call(grant: Grant) -> int:
    """Count one call against the turn's ``MAX_CALLS`` (a byte appended to a file beside the
    grant, so a server agy restarts keeps the count) and return how many are left.  Raises
    Failed("SEARCH_BUDGET") when there is none."""
    path = os.path.join(grant.dir, CALLS_NAME)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, b".")
            used = os.fstat(fd).st_size
        finally:
            os.close(fd)
    except OSError as e:
        raise GrantError("this turn's search grant has ended") from e
    if used > MAX_CALLS:
        raise Failed("SEARCH_BUDGET", f"this turn's {MAX_CALLS} searches are used up; go on with read_file and "
                                      "what the prompt shows")
    return MAX_CALLS - used


def check_args(mode: object, query: object, path: object, max_hits: object) -> tuple[str, str, str | None, int]:
    """The arguments as the search takes them, or Refused: ``path`` without a leading ``./`` or
    a trailing ``/`` (None for the whole tree), ``max_hits`` within 1..MAX_HITS."""
    if mode not in MODES:
        raise Refused('mode must be "grep" (lines holding a text) or "files" (tracked paths holding a text)')
    if not isinstance(query, str) or not query:
        raise Refused("query must be a non-empty text")
    if "\0" in query or "\n" in query or "\r" in query:
        raise Refused("query must be one line of text: no line break or NUL (search for each line by itself)")
    if len(query.encode("utf-8", "surrogatepass")) > MAX_QUERY:
        raise Refused(f"query is longer than {MAX_QUERY} bytes")
    if path is not None and not isinstance(path, str):
        raise Refused("path must be a file or directory path from the repository's root")
    if isinstance(max_hits, bool) or not isinstance(max_hits, int):
        raise Refused(f"max_hits must be a number from 1 to {MAX_HITS}")
    scope = path
    if scope is not None:
        if "\0" in scope or "\n" in scope or "\r" in scope:
            raise Refused("path must not hold a line break or NUL")
        if len(scope.encode("utf-8", "surrogatepass")) > MAX_PATH:
            raise Refused(f"path is longer than {MAX_PATH} bytes")
        if scope.startswith("/"):
            raise Refused("path must be relative to the repository's root, not absolute: only the head "
                          "commit's tracked files are searched")
        if scope.startswith(":"):
            raise Refused("path must be a plain file or directory path: no pathspec magic")
        while scope.startswith("./"):
            scope = scope[2:]
        scope = scope.rstrip("/")
        if scope in ("", "."):
            scope = None
        elif any(part in ("..", ".", "") for part in scope.split("/")):
            raise Refused("path must be a plain path inside the repository: no `..`, `.` or empty part")
    return mode, query, scope, max(1, min(int(max_hits), MAX_HITS))


def _git(store: str) -> list[str]:
    """The start of every git command: the granted store as a bare repository (no work tree,
    wherever it runs), nothing replaced, no pager, no lock, and a fixed reading of the options a
    repository's own config could turn."""
    git = shutil.which("git") or "git"
    return [git, f"--git-dir={store}", "--no-replace-objects", "--no-pager", "--no-optional-locks",
            "-c", "core.bare=true", "-c", "core.quotePath=false", "-c", "core.fsmonitor=false",
            "-c", "core.untrackedCache=false", "-c", "grep.column=false", "-c", "grep.lineNumber=true",
            "-c", "grep.patternType=fixed", "-c", "grep.extendedRegexp=false", "-c", "grep.fallbackToNoIndex=false",
            "-c", "grep.fullName=true", "-c", "submodule.recurse=false"]


def _env() -> dict[str, str]:
    """git's whole environment: nothing inherited but PATH (where git itself is found)."""
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": "/nonexistent", "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_PAGER": "cat", "PAGER": "cat", "GIT_ASKPASS": "false",
            "SSH_ASKPASS": "false", "GIT_SSH_COMMAND": "false", "GIT_EXTERNAL_DIFF": ""}


def argv(grant: Grant, mode: str, query: str, scope: str | None) -> list[str]:
    """The one git command of a search.  The commit's own attributes decide what is binary
    (``--attr-source``): without it git would look for ``.gitattributes`` files on disk."""
    base = [*_git(grant.git_dir), f"--attr-source={grant.head}"]
    spec = [f":(literal){scope}"] if scope is not None else []
    if mode == "grep":
        return [*base, "grep", "-F", "-n", "-I", "--no-textconv", "-z", "--no-color", "--full-name",
                "--no-recurse-submodules", "-e", query, grant.head, "--", *spec]
    return [*base, "ls-tree", "-r", "-z", "--full-tree", grant.head, "--", *spec]


def _read(grant: Grant, cmd: list[str], enough, limit: float) -> tuple[bytes, str]:
    """Run ``cmd`` and read its output until it ends ("done"), ``enough(bytes)`` says so or
    MAX_RAW is read ("cut"); raises Failed on a timeout (``limit`` seconds), a revoked grant or
    an error of git's.  Its process group is killed whatever happens."""
    try:
        proc = subprocess.Popen(cmd, cwd="/", env=_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        raise Failed("SEARCH_FAILED", f"git could not be started ({e.strerror})") from e
    _record(grant, proc.pid)  # for ``revoke``; the look below sees a revocation that missed it
    out = bytearray()
    end = time.monotonic() + limit
    how = "done"
    try:
        fd = proc.stdout.fileno()
        while True:
            if revoked(grant):
                raise GrantError("this turn's search grant has ended")
            left = end - time.monotonic()
            if left <= 0:
                raise Failed("SEARCH_TIMEOUT", f"the search took over {TIMEOUT_S} seconds and was stopped: nothing "
                                               "is known about its matches. Narrow it with `path`, or search for "
                                               "a longer text")
            if not select.select([fd], [], [], min(POLL_S, left))[0]:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            out += chunk
            if len(out) > MAX_RAW or enough(out):
                how = "cut"
                break
        if how == "done":
            code = proc.wait(timeout=max(0.1, end - time.monotonic()))
            # git grep exits 1 for no match; anything else is an error, never an empty result.
            if code not in ((0, 1) if "grep" in cmd else (0,)):
                raise Failed("SEARCH_FAILED", f"git failed (exit {code}): nothing is known about the matches")
    except subprocess.TimeoutExpired:
        raise Failed("SEARCH_TIMEOUT", f"the search took over {TIMEOUT_S} seconds and was stopped") from None
    finally:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass
        proc.stdout.close()
        proc.wait()
    return bytes(out), how


def _grep_record(raw: bytes | bytearray, at: int) -> tuple[bytes, int, bytes, int] | None:
    """The record of ``git grep -z -n`` output that starts at ``at``: (name, line number, text,
    where the next starts), or None when what is there isn't a whole record.  A record is
    ``<commit>:<path> NUL <line number> NUL <text> LF``: the path is read up to its NUL, so a
    line break in a file's name is part of the name, never the end of a record (codex-2)."""
    a = raw.find(b"\0", at)
    b = raw.find(b"\0", a + 1) if a >= 0 else -1
    end = raw.find(b"\n", b + 1) if b >= 0 else -1
    if end < 0 or not raw[a + 1:b].isdigit():
        return None
    return bytes(raw[at:a]), int(raw[a + 1:b]), bytes(raw[b + 1:end]), end + 1


def grep_records(raw: bytes | bytearray) -> tuple[list[tuple[bytes, int, bytes]], bool]:
    """(the whole records of ``raw``, whether they are all of it)."""
    out, at = [], 0
    while at < len(raw):
        rec = _grep_record(raw, at)
        if rec is None:
            return out, False
        out.append(rec[:3])
        at = rec[3]
    return out, True


class _Records:
    """Counts the whole records of output that keeps growing, each read once."""

    def __init__(self):
        self.n = self.at = 0

    def count(self, raw: bytearray) -> int:
        while (rec := _grep_record(raw, self.at)) is not None:
            self.n, self.at = self.n + 1, rec[3]
        return self.n


def _text(raw: bytes) -> str:
    return _CONTROL.sub("?", raw.decode("utf-8", "replace"))


def search(grant: Grant, mode: str, query: str, scope: str | None, max_hits: int = DEFAULT_HITS) -> dict:
    """One search of ``grant``'s commit (arguments as ``check_args`` gives them): {"status":
    "complete" or "truncated", "hits": [...], ...}.  ``complete`` with no hits means there are
    none.  Raises Failed (timeout, git error) or GrantError (revoked meanwhile)."""
    limit = min(TIMEOUT_S, grant.deadline - DEADLINE_MARGIN_S - time.time())
    if limit <= 0:
        raise GrantError("this turn's time for searches is up")
    prefix = f"{grant.head}:".encode()
    hits: list[dict] = []
    size = 0
    why = None
    if mode == "grep":
        seen = _Records()
        raw, how = _read(grant, argv(grant, mode, query, scope), lambda b: seen.count(b) > max_hits, limit)
        records, whole = grep_records(raw)
        if not whole and how == "done":
            raise Failed("SEARCH_FAILED", "git's answer couldn't be read: nothing is known about the matches")
        for name, number, line in records:
            if not name.startswith(prefix):
                raise Failed("SEARCH_FAILED", "git's answer couldn't be read: nothing is known about the matches")
            text = _text(line)
            hit = {"path": _text(name[len(prefix):]), "line": number, "text": text[:MAX_TEXT]}
            if len(text) > MAX_TEXT:
                hit["text_cut"] = True
            why = "max_hits" if len(hits) >= max_hits else None
            if why is None:
                size += len(json.dumps(hit))
                why = "output" if size > MAX_OUTPUT else None
            if why:
                break
            hits.append(hit)
        if why is None and how == "cut":
            why = "max_hits" if len(hits) >= max_hits else "output"
    else:
        raw, how = _read(grant, argv(grant, mode, query, scope), lambda b: False, limit)
        entries = raw.split(b"\0")
        if how == "cut":
            entries = entries[:-1]
        needle = query.encode("utf-8", "surrogatepass")
        under = None if scope is None else scope.encode("utf-8", "surrogatepass")
        for rec in entries:
            meta, tab, name = rec.partition(b"\t")
            # Only regular files: a symlink (120000) or a submodule (160000) is never listed.
            if not tab or not meta.startswith((b"100644 ", b"100755 ")) or needle not in name:
                continue
            if under is not None and name != under and not name.startswith(under + b"/"):
                continue
            hit = {"path": _text(name)}
            why = "max_hits" if len(hits) >= max_hits else None
            if why is None:
                size += len(json.dumps(hit))
                why = "output" if size > MAX_OUTPUT else None
            if why:
                break
            hits.append(hit)
        if why is None and how == "cut":
            why = "output"
    if revoked(grant):  # a result that raced the revocation is never returned
        raise GrantError("this turn's search grant has ended")
    out = {"status": "truncated" if why else "complete", "mode": mode, "count": len(hits), "hits": hits}
    if why:
        out["truncated_by"] = why
        out["note"] = ("there are more matches than shown: narrow the search with `path` or a longer query"
                       + (f" (max_hits is at most {MAX_HITS})" if why == "max_hits" else ""))
    elif not hits:
        out["note"] = ("no match in the head commit's tracked files" + (f" under {scope}" if scope else "")
                       + " (binary files, symlinks and submodules aren't searched)")
    return out


def call(mode: object, query: object, path: object = None, max_hits: object = DEFAULT_HITS,
         env: dict[str, str] | os._Environ | None = None) -> dict:
    """The tool: one call's answer, an ``error`` code and message when there is no result
    (SEARCH_UNAVAILABLE: no usable grant; SEARCH_REFUSED: an argument; SEARCH_BUDGET,
    SEARCH_TIMEOUT, SEARCH_FAILED)."""
    try:
        grant = load_grant(env)
        args = check_args(mode, query, path, max_hits)
        left = take_call(grant)
        out = search(grant, *args)
        load_grant(env)  # still this turn's, unrevoked and in time, now that there is a result
    except GrantError as e:
        return {"error": "SEARCH_UNAVAILABLE", "message": str(e)}
    except Refused as e:
        return {"error": "SEARCH_REFUSED", "message": str(e)}
    except Failed as e:
        return {"error": e.code, "message": str(e)}
    return {**out, "calls_left": left}
