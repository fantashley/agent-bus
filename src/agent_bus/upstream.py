"""Upstream source files (#300): verbatim copies of third-party files at a pinned commit.

A peer may need to know how a library or module it doesn't have behaves.  Antigravity has no
shell and its web search gives summaries, not a file's lines, so the request's author names
the files (``upstream_sources``) and agent-bus fetches them before the first peer turn into a
read-only copy every peer reads like a read repo's (#118):

    <state>/snapshots/<thread id>/.read/u-<digest>/<owner>/<repo>/<commit>/<path>
    <state>/snapshots/<thread id>/.read/u-<digest>.json   what is in it

An entry is ``owner/repo@<full commit id>:path/to/file``: a GitHub repository, a commit (never
a branch or tag, which move) and one file, fetched from raw.githubusercontent.com only, with
an anonymous GET: no proxy from the environment, no redirects, no credentials or cookies.
Only the request that starts a thread takes them (pinned in its refs); a sweep removes the
copy with the thread's directory, and a later job fetches the same pins again.  The copy is
all or nothing: every file within the caps, or none and the reason.  A thread whose repo, or
a read repo, turns web search off gets no copy, and such a request is refused."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Callable

from . import snapshot

HOST = "raw.githubusercontent.com"
# The most files one thread may name, each one's and all of them together's most bytes, and
# the time all of them may take to fetch.
MAX_SOURCES = 16
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
FETCH_DEADLINE_S = 20.0
MAX_PATH_CHARS = 1024
# GitHub's owner (user or organization) and repository names.
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO = re.compile(r"[A-Za-z0-9._-]{1,100}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
FORM = "`owner/repo@<full commit id>:path/to/file`"


def parse(entries: list | None) -> list[dict] | None:
    """Check a request's ``upstream_sources``; each as {"repo": "owner/repo", "commit_id",
    "path"}, or None when there are none.  Raises ValueError saying what is wrong."""
    if entries is None:
        return None
    if not isinstance(entries, list) or not all(isinstance(e, str) and e.strip() for e in entries):
        raise ValueError(f"upstream_sources must be a list of files, each {FORM}")
    if len(entries) > MAX_SOURCES:
        raise ValueError(f"{len(entries)} upstream_sources; at most {MAX_SOURCES} files are allowed")
    out: list[dict] = []
    for entry in entries:
        # Never stripped: a path may end in a space, and another file may have the name without
        # it (codex-3).
        m = re.fullmatch(r"([^/@:]+)/([^/@:]+)@([^:]*):(.+)", entry, re.S)
        if not m:
            raise ValueError(f"upstream_sources entry {entry!r} is not {FORM} (a GitHub repository)")
        owner, repo, commit, path = m.groups()
        if not _OWNER.fullmatch(owner) or not _REPO.fullmatch(repo) or repo in (".", ".."):
            raise ValueError(f"upstream_sources entry {entry!r}: {owner}/{repo} is not a GitHub owner/repo name")
        if not _COMMIT.fullmatch(commit):
            raise ValueError(f"upstream_sources entry {entry!r}: {commit!r} is not a full commit id (40 or 64 "
                             "lowercase hex digits); a branch or tag can move, so pin the commit it points at, "
                             "e.g. `git ls-remote https://github.com/OWNER/REPO REF`")
        if len(path) > MAX_PATH_CHARS or not snapshot._safe(path) or any(ord(c) < 32 or ord(c) == 127 for c in path):
            raise ValueError(f"upstream_sources entry {entry!r}: {path!r} is not a plain relative file path")
        if snapshot.tool_config(path):
            raise ValueError(f"upstream_sources entry {entry!r}: {path} is tool configuration (.github/, "
                             "AGENTS.md and the like), which agent-bus never gives peers to read; paste the "
                             "lines you need in evidence instead")
        src = {"repo": f"{owner}/{repo}", "commit_id": commit, "path": path}
        if src in out:
            raise ValueError(f"upstream_sources lists {entry!r} twice")
        out.append(src)
    return out or None


def url(src: dict) -> str:
    return f"https://{HOST}/{src['repo']}/{src['commit_id']}/{urllib.parse.quote(src['path'], safe='/')}"


def local(src: dict) -> str:
    """Where the file sits in the copy, relative to it."""
    return f"{src['repo']}/{src['commit_id']}/{src['path']}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        raise urllib.error.HTTPError(req.full_url, code, f"redirected ({code}), which agent-bus doesn't follow",
                                     headers, fp)


# Only these handlers: no proxy from the environment, no redirects, no cookies, no credentials.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
_OPENER.addheaders = [("User-Agent", "agent-bus")]


def fetch(src: dict, limit: int, deadline: float) -> bytes:
    """``src``'s bytes, at most ``limit`` (MAX_FILE_BYTES); raises OSError saying why not.
    The caller's wait ends at the deadline whatever the server does: a socket timeout bounds
    each operation, not the whole fetch (codex-2), so the GET runs in a daemon thread that is
    abandoned once the deadline passes.  That thread may go on reading for as long as the
    server keeps sending within each socket timeout (at most ``limit`` bytes, into memory
    nothing reads); its result is dropped."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise OSError(f"the {FETCH_DEADLINE_S:.0f} s fetch deadline passed")
    out: list = []
    worker = threading.Thread(target=lambda: out.append(_get(src, limit, left)), daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if not out or time.monotonic() > deadline:  # a result that came in late is late (codex-4)
        raise OSError(f"the {FETCH_DEADLINE_S:.0f} s fetch deadline passed")
    if isinstance(out[0], OSError):
        raise out[0]
    return out[0]


def _get(src: dict, limit: int, timeout: float) -> bytes | OSError:
    """One GET of ``src``: its bytes, or the OSError saying why not."""
    try:
        with _OPENER.open(urllib.request.Request(url(src), method="GET"), timeout=timeout) as res:
            if res.status != 200:
                return OSError(f"HTTP {res.status}")
            body = b""
            while len(body) <= limit:
                chunk = res.read(64 * 1024)
                if not chunk:
                    # http.client returns a short body when the connection closes early (codex-1).
                    length = res.headers.get("Content-Length")
                    if length is not None and (not length.strip().isdigit() or int(length) != len(body)):
                        return OSError(f"its response was cut short ({len(body)} of {length} bytes)")
                    return body
                body += chunk
            return OSError(f"over {limit // 1024} KiB" if limit >= 1024 else f"over {limit} bytes")
    except urllib.error.HTTPError as e:
        return OSError("not found at that commit (HTTP 404)" if e.code == 404 else f"HTTP {e.code}")
    except urllib.error.URLError as e:
        return OSError(f"could not be fetched ({e.reason})")
    except TimeoutError:
        return OSError(f"the {FETCH_DEADLINE_S:.0f} s fetch deadline passed")
    except OSError as e:
        return OSError(f"could not be fetched ({e})")
    except Exception as e:  # noqa: BLE001 (http.client's HTTPException: a cut-off or malformed response)
        return OSError(f"could not be fetched ({e!r})")


def ensure(thread_id: str, sources: list[dict], max_bytes: int, cancelled: Callable[[], bool] | None = None,
           fetcher: Callable[[dict, int, float], bytes] | None = None) -> snapshot.ReadCopy:
    """The copy of ``sources`` for ``thread_id``, made now or reused: a ReadCopy whose
    ``files`` are paths relative to it, or no ``path`` and the reason.  Never raises for a
    fetch problem.  The caller holds the thread (``snapshot.hold``) while its turns read it."""
    digest = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()[:16]
    copy = snapshot.ReadCopy(repo="upstream sources", commit=digest)
    if not snapshot._ID.fullmatch(thread_id):
        copy.reason = "the thread id can't name a directory"
        return copy
    cap = min(MAX_TOTAL_BYTES, max_bytes)
    if max_bytes <= 0:
        copy.mode, copy.reason = "over_cap", "snapshots are turned off (max_snapshot_bytes is 0)"
        return copy
    with snapshot._locked(thread_id, cancelled=cancelled) as mine:
        if not mine:
            copy.reason = ("the job was cancelled" if cancelled is not None and cancelled()
                           else "another worker is still writing it")
            return copy
        rdir = snapshot.root() / thread_id / ".read"
        rdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        final, meta = rdir / f"u-{digest}", rdir / f"u-{digest}.json"
        if final.is_dir():  # never removed here: another worker's turn may read it
            try:
                data = json.loads(meta.read_text())
                files, size = list(data["files"]), int(data["bytes"])
            except (OSError, ValueError, KeyError, TypeError):
                copy.reason = "an earlier copy can't be read (it is made again once no job runs on the thread)"
                return copy
            if size > cap:
                copy.mode, copy.reason = "over_cap", "its copy is over agent-bus's snapshot size cap"
                return copy
            copy.path, copy.files, copy.mode = str(final), files, "full"
            return copy
        meta.unlink(missing_ok=True)
        tmp = rdir / f".tmp-{uuid.uuid4().hex}"
        deadline = time.monotonic() + FETCH_DEADLINE_S
        total = 0
        try:
            tmp.mkdir(mode=0o700)
            for src in sources:
                if cancelled is not None and cancelled():
                    raise OSError("the job was cancelled")
                try:
                    body = (fetcher or fetch)(src, min(MAX_FILE_BYTES, cap - total), deadline)
                except OSError as e:
                    raise OSError(f"{src['repo']}@{src['commit_id'][:12]}:{src['path']}: {e}") from None
                total += len(body)
                if total > cap:
                    raise OSError(f"the files are over {cap // 1024} KiB together")
                target = tmp / local(src)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(body)
                    os.fchmod(f.fileno(), 0o444)
            copy.files = sorted(local(s) for s in sources)
            snapshot._read_only(tmp)
            part = rdir / f".tmp-{uuid.uuid4().hex}.json"
            part.write_text(json.dumps({"sources": sources, "files": copy.files, "bytes": total}))
            os.replace(part, meta)
            os.rename(tmp, final)
        except OSError as e:
            snapshot.remove(tmp)
            copy.files, copy.reason = [], str(e)
            return copy
        copy.path, copy.mode = str(final), "full"
        return copy
