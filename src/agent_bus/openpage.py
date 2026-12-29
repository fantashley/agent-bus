"""``open_page``: one public web page as text, for a peer whose CLI has no page tool (#462,
t-a6c4cf, P5).

agy searches the web but offers the model nothing that opens a result.  ``open_page`` is a tool of
the agent-bus MCP server that a turn loads when web search is on for it, next to ``search_head``
or ``run_in_copy`` when the turn has one of those.  It is narrower than the page tools Claude and
Codex have of their own:

- **Given addresses only** (``allowed``).  An address can carry data out, so a peer can't make one
  up.  It may open: a link its web search gave it (Google's own redirect address, which leads
  where Google recorded); an address in the thread's request, evidence, notes or another
  participant's message (``given``: none that the peer's own messages brought in); the final
  address of a page it opened earlier on the thread; and a link ``open_page`` has shown it this
  turn.  Anything else is refused before its name is looked up.
- **The request** is made by ``webfetch.py`` in a process of its own, with nothing inherited but
  where the CA certificates are: https to public addresses only, no cookies, credentials or proxy.
  It is killed at ``TIMEOUT_S``, or when the grant is revoked.
- **Caps:** ``MAX_FETCHES`` pages and ``MAX_CALLS`` calls a turn, counted on disk beside the
  grant, so a server that is started again keeps the count.  A page comes in parts; a
  further one is read from the text already fetched.
- **The grant** is headsearch's (``publish``, ``read_spec``, ``revoke``): one per turn, naming the
  addresses given, the turn's tag, owner, deadline and the MCP executable that was checked.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import headsearch, webfetch
from .headsearch import GrantError

SPEC_ENV = "AGENT_BUS_PAGES"
WORK_ENV = headsearch.WORK_ENV
DIR_PREFIX = "pages-"
TOOL = "open_page"
# What `self-host-info` names when the build's MCP server has the tool (headbuild.FEATURES).
FEATURE = "agy_pages"

TIMEOUT_S = webfetch.TIMEOUT_S
MAX_FETCHES = 10
MAX_CALLS = 20
MAX_GIVEN = 500    # addresses from the thread
MAX_SHOWN = 2000   # links shown in a turn
MAX_ANSWER = 4 * 1024 * 1024  # bytes of webfetch.py's answer
# Beside the grant: a byte for each call and each fetch, the links shown, and a file for each page
# opened.  The last two are each put in place whole, so a server that is stopped leaves no part of one.
CALLS_NAME, FETCHES_NAME, SHOWN_NAME, LOCK_NAME, PAGE_PREFIX = "calls", "fetches", "shown.json", "lock", "page-"
# What the fetch may take from the environment: where the CA certificates are, for a Python whose
# own default isn't this system's.
CA_ENV = ("SSL_CERT_FILE", "SSL_CERT_DIR", "NIX_SSL_CERT_FILE")

# A link of Google's search grounding: an opaque token that leads where Google recorded.
_GROUNDING = re.compile(r"https://vertexaisearch\.cloud\.google\.com/grounding-api-redirect/[A-Za-z0-9_=-]{16,960}")


class Refused(Exception):
    """An argument the tool doesn't take."""


class Failed(Exception):
    """The page wasn't had: ``code`` says how."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Grant:
    tag: str
    deadline: float
    dir: str
    owner: tuple[int, str] | None = None
    addresses: frozenset[str] = field(default_factory=frozenset)


def given(texts: list[tuple[bool, str]]) -> list[str]:
    """The addresses a peer was given: those in ``texts``, (whether it is the peer's own, text) in
    the order they were written, without any that the peer's own text brought in.  The newest
    MAX_GIVEN."""
    own: set[str] = set()
    out: dict[str, None] = {}
    for mine, text in texts:
        for a in webfetch.addresses(text or "", loose=mine):
            if mine and a not in out:
                own.add(a)
            elif not mine and a not in own:
                out[a] = None
    return list(out)[-MAX_GIVEN:]


def write_grant(thread_id: str, tag: str, addresses: list[str], deadline: float,
                server: tuple[str, str] | None = None, owner: int | None = None) -> str:
    """Write a turn's grant and return its path.  Raises OSError if it can't."""
    return headsearch.publish(thread_id, DIR_PREFIX, "page", lambda tmp: {"addresses": list(addresses)},
                              tag, deadline, server, owner)


def load_grant(env: dict[str, str] | os._Environ | None = None, now: float | None = None) -> Grant:
    """This process's grant, read from disk and checked again on every call.  Raises GrantError
    saying why there is none."""
    data, d, owner = headsearch.read_spec(env, SPEC_ENV, DIR_PREFIX, "page", TOOL, now)
    addresses = data.get("addresses")
    if not isinstance(addresses, list) or not all(isinstance(a, str) for a in addresses):
        raise GrantError("the page grant is malformed")
    return Grant(tag=data["tag"], deadline=float(data["deadline"]), dir=d, owner=owner, addresses=frozenset(addresses))


def revoke(spec_path: str, wait_s: float = 5) -> bool:
    return headsearch.revoke(spec_path, wait_s, DIR_PREFIX)


def sweep() -> list[str]:
    return headsearch.sweep(DIR_PREFIX)


def _count(grant: Grant, name: str) -> int:
    """Add one to a count beside the grant; what it is now."""
    try:
        fd = os.open(os.path.join(grant.dir, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, b".")
            return os.fstat(fd).st_size
        finally:
            os.close(fd)
    except OSError as e:
        raise GrantError("this turn's page grant has ended") from e


def _put(d: str, name: str, data: object) -> None:
    """Write a file beside the grant whole, in place of any earlier one.  Raises OSError."""
    tmp = Path(d, f".{name}-{secrets.token_hex(4)}")
    headsearch._write(tmp, json.dumps(data))
    os.replace(tmp, Path(d, name))


def _pages(d: str) -> list[dict]:
    """The pages opened under the grant in ``d``, in order."""
    out = []
    for p in sorted(Path(d).glob(f"{PAGE_PREFIX}*.json")):
        with contextlib.suppress(OSError, ValueError):
            out.append(json.loads(p.read_text()))
    return out


def _shown(d: str) -> list[str]:
    try:
        return json.loads(Path(d, SHOWN_NAME).read_text())
    except (OSError, ValueError):
        return []


def allowed(grant: Grant, url: str) -> bool:
    """Whether ``url`` (normalized) is one the peer was given."""
    return (url in grant.addresses or bool(_GROUNDING.fullmatch(url)) or url in _shown(grant.dir)
            or any(url == p["url"] for p in _pages(grant.dir)))


def _show(grant: Grant, links: list[str]) -> None:
    """Note links the peer is about to be shown, up to MAX_SHOWN a turn, one call at a time."""
    if not links:
        return
    fd = os.open(os.path.join(grant.dir, LOCK_NAME), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        have = _shown(grant.dir)
        new = [a for a in dict.fromkeys(links) if a not in set(have)][:max(0, MAX_SHOWN - len(have))]
        if new:
            _put(grant.dir, SHOWN_NAME, have + new)
    finally:
        os.close(fd)


def opened(spec_path: str) -> list[str]:
    """The final addresses of the pages opened under a grant, for the worker to record before it
    revokes it."""
    return list(dict.fromkeys(p["url"] for p in _pages(os.path.dirname(spec_path))))


def _env() -> dict[str, str]:
    return {k: os.environ[k] for k in CA_ENV if os.environ.get(k)}


def fetch(grant: Grant, url: str) -> dict:
    """webfetch.py's page for ``url``, from a process of its own that doesn't outlive the call."""
    limit = min(TIMEOUT_S, grant.deadline - headsearch.DEADLINE_MARGIN_S - time.time())
    if limit <= 0:
        raise GrantError("this turn's time for pages is up")
    try:
        proc = subprocess.Popen([sys.executable, "-I", "-B", webfetch.__file__], cwd="/", env=_env(),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError as e:
        raise Failed("PAGE_FAILED", "the page could not be opened: its process didn't start") from e
    headsearch._record(grant, proc.pid)
    out = bytearray()
    end = time.monotonic() + limit
    try:
        try:
            proc.stdin.write(json.dumps({"url": url, "seconds": limit}).encode())
            proc.stdin.close()
        except OSError:
            pass  # it died: no answer below
        fd = proc.stdout.fileno()
        while True:
            if headsearch.revoked(grant):
                raise GrantError("this turn's page grant has ended")
            left = end - time.monotonic()
            if left <= 0:
                raise Failed("PAGE_TIMEOUT", f"the page took over {TIMEOUT_S} seconds and was stopped")
            if not select.select([fd], [], [], min(headsearch.POLL_S, left))[0]:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            out += chunk
            if len(out) > MAX_ANSWER:
                raise Failed("PAGE_FAILED", "the page is too large to read")
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.stdout.close()
        proc.wait()
    if headsearch.revoked(grant):  # which kills the fetch
        raise GrantError("this turn's page grant has ended")
    if proc.returncode == -signal.SIGALRM:  # its own limit, which holds without this process too
        raise Failed("PAGE_TIMEOUT", f"the page took over {TIMEOUT_S} seconds and was stopped")
    try:
        got = json.loads(out)
    except ValueError:
        raise Failed("PAGE_FAILED", "the page could not be read") from None
    if "refused" in got:
        raise Failed("PAGE_REFUSED", f"the page wasn't opened: {got['refused']}")
    if "failed" in got:
        raise Failed("PAGE_FAILED", f"the page wasn't read: {got['failed']}")
    return got["page"]


def self_check() -> int:
    """`agent-bus page-check`: webfetch.py's checks of its own refusals, run as a page's fetch is."""
    return subprocess.run([sys.executable, "-I", "-B", webfetch.__file__, "--self-check"], cwd="/", env=_env(),
                          stdin=subprocess.DEVNULL).returncode


def _kept(grant: Grant, url: str) -> dict | None:
    """The page at ``url`` as fetched earlier this turn (asked for by that address, or found there)."""
    return next((p for p in _pages(grant.dir) if url in (p["asked"], p["url"])), None)


def open_page(grant: Grant, url: object, part: object = 1) -> dict:
    """One call's result.  Raises Refused, Failed or GrantError."""
    if isinstance(part, bool) or not isinstance(part, int) or part < 1:
        raise Refused("part must be a number from 1")
    calls = _count(grant, CALLS_NAME)
    if calls > MAX_CALLS:
        raise Failed("PAGE_BUDGET", f"this turn's {MAX_CALLS} calls are used up; go on without more pages")
    try:
        asked = webfetch.normalize(url)
    except webfetch.Refused as e:
        raise Refused(f"that address isn't opened: {e}") from None
    if not allowed(grant, asked):
        raise Refused("that address wasn't given to you: open only links from your web search, the thread or a page "
                      "open_page returned, copied exactly. A search result's link is its "
                      "https://vertexaisearch.cloud.google.com/grounding-api-redirect/... address under \"Sources:\", "
                      "not the page's own address or one in the summary's text")
    page = _kept(grant, asked)
    if page is None:
        if _count(grant, FETCHES_NAME) > MAX_FETCHES:
            raise Failed("PAGE_BUDGET", f"this turn's {MAX_FETCHES} pages are used up; further parts of a page "
                                        "already opened can still be read")
        page = {"asked": asked, **fetch(grant, asked)}
        _put(grant.dir, f"{PAGE_PREFIX}{time.time_ns():020}-{secrets.token_hex(4)}.json", page)
    parts = page["parts"]
    if part > len(parts):
        raise Refused(f"the page has {len(parts)} part{'s' if len(parts) > 1 else ''}")
    now = parts[part - 1]
    _show(grant, now["links"])
    fence = f"page-{secrets.token_hex(6)}"
    title = f"Title: {page['title']}\n\n" if part == 1 and page["title"] else ""
    out = {"url": page["url"], "part": part, "parts": len(parts), "calls_left": MAX_CALLS - calls,
           "text": f"<{fence}>\n{title}{now['text'] or '(no text)'}\n</{fence}>"}
    if page["cut"] and part == len(parts):
        out["cut"] = "the page is longer than what is kept of it"
    return out


def call(url: object, part: object = 1, env: dict[str, str] | os._Environ | None = None) -> dict:
    """The tool: one call's answer, or an ``error`` code and message (PAGE_UNAVAILABLE: no usable
    grant; PAGE_REFUSED; PAGE_BUDGET; PAGE_TIMEOUT; PAGE_FAILED)."""
    try:
        out = open_page(load_grant(env), url, part)
        load_grant(env)  # still this turn's, unrevoked and in time, now that there is a result
    except GrantError as e:
        return {"error": "PAGE_UNAVAILABLE", "message": str(e)}
    except Refused as e:
        return {"error": "PAGE_REFUSED", "message": str(e)}
    except Failed as e:
        return {"error": e.code, "message": str(e)}
    except OSError:
        return {"error": "PAGE_UNAVAILABLE", "message": "this turn's page grant has ended"}
    return out
