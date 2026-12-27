"""#300: upstream source files, named by the request's author at a pinned GitHub commit, are
fetched by agent-bus into a read-only copy that every peer, Antigravity included, reads."""
import http.server
import json
import os
import stat
import threading
import time
import urllib.request

import pytest

from agent_bus import config as cfg
from agent_bus import headbuild, prompts, snapshot, upstream
from agent_bus.db import HUMAN, BusError
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_read_repos import allow, calls, library, set_repos
from test_review_rounds import git_repo
from conftest import agy_reads

C1, C2 = "a" * 40, "b" * 40
HM = f"nix-community/home-manager@{C1}:modules/misc/nixpkgs.nix"
LIB = f"psf/requests@{C2}:src/requests/api.py"


def fake_fetch(files, seen=None):
    """A fetcher serving ``files`` ({url: bytes}); anything else is a 404."""
    def fetch(src, limit, deadline):
        if seen is not None:
            seen.append(upstream.url(src))
        body = files.get(upstream.url(src))
        if body is None:
            raise OSError("not found at that commit (HTTP 404)")
        if len(body) > limit:
            raise OSError(f"over {upstream.size_text(limit)}")
        return body
    return fetch


def test_parse_takes_github_files_at_a_full_commit_and_refuses_the_rest():
    assert upstream.parse(None) is None
    assert upstream.parse([HM, LIB]) == [
        {"repo": "nix-community/home-manager", "commit_id": C1, "path": "modules/misc/nixpkgs.nix"},
        {"repo": "psf/requests", "commit_id": C2, "path": "src/requests/api.py"}]
    for bad, msg in (("x", "must be a list"), ([3], "must be a list"), ([""], "must be a list"),
                     (["owner/repo"], "is not `owner/repo@"),
                     ([f"https://github.com/o/r@{C1}:a.py"], "is not `owner/repo@"),
                     ([f"o/r@main:a.py"], "not a full commit id"), ([f"o/r@{C1[:12]}:a.py"], "not a full commit id"),
                     ([f"o/r@{C1.upper()}:a.py"], "not a full commit id"),
                     ([f"-o/r@{C1}:a.py"], "not a GitHub owner/repo"), ([f"o/..@{C1}:a.py"], "not a GitHub owner/repo"),
                     ([f"o/r@{C1}:../a.py"], "not a plain relative file path"),
                     ([f"o/r@{C1}:/etc/passwd"], "not a plain relative file path"),
                     ([f"o/r@{C1}:a//b"], "not a plain relative file path"),
                     ([f"o/r@{C1}:a\nb"], "not a plain relative file path"),
                     ([f"o/r@{C1}:.github/workflows/ci.yml"], "tool configuration"),
                     ([f"o/r@{C1}:sub/AGENTS.md"], "tool configuration"),
                     ([HM, HM], "twice"), ([f"o/r@{C1}:f{i}" for i in range(17)], "at most 16")):
        with pytest.raises(ValueError, match=msg):
            upstream.parse(bad)
    # A path is taken exactly as given: a trailing space is part of the name, a tab is refused (codex-3).
    assert upstream.parse([f"o/r@{C1}:file "])[0]["path"] == "file "
    for bad in (f"o/r@{C1}:file\t", f" o/r@{C1}:file", f"o/r@{C1}:file\n"):
        with pytest.raises(ValueError):
            upstream.parse([bad])
    assert upstream.url({"repo": "o/r", "commit_id": C1, "path": "a b/c#d?.py"}) == \
        f"https://raw.githubusercontent.com/o/r/{C1}/a%20b/c%23d%3F.py"


def test_the_opener_takes_no_proxy_and_follows_no_redirect(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:1")
    kinds = {type(h) for h in upstream._OPENER.handlers}
    assert upstream._NoRedirect in kinds and urllib.request.HTTPRedirectHandler not in kinds
    proxies = [h for h in upstream._OPENER.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert all(not h.proxies for h in proxies)  # ProxyHandler({}) isn't even kept
    assert not any(isinstance(h, (urllib.request.HTTPCookieProcessor, urllib.request.AbstractBasicAuthHandler,
                                  urllib.request.AbstractDigestAuthHandler)) for h in upstream._OPENER.handlers)


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict = {}

    def do_GET(self):  # noqa: N802
        code, headers, body = self.routes.get(self.path, (404, {}, b""))
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        if "Content-Length" not in headers:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        for part in body if isinstance(body, list) else [body]:
            if isinstance(part, float):
                time.sleep(part)  # a slow server
            else:
                self.wfile.write(part)
                self.wfile.flush()

    def log_message(self, *a):
        pass


def test_fetch_reads_exact_bytes_caps_them_and_refuses_redirects(env, monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    src = {"repo": "o/r", "commit_id": C1, "path": "a.py"}
    monkeypatch.setattr(upstream, "url", lambda s: f"{base}/{s['path']}")
    _Handler.routes = {"/a.py": (200, {}, b"\x00exact\xffbytes\n"), "/big": (200, {}, b"x" * 2000),
                       "/moved": (302, {"Location": f"{base}/a.py"}, b""),
                       "/short": (200, {"Content-Length": "10"}, b"abc"),
                       "/slow": (200, {"Content-Length": "4"}, [b"ab", 0.3, b"c", 2.0, b"d"])}
    try:
        far = upstream.time.monotonic() + 10
        assert upstream.fetch(src, 1000, far) == b"\x00exact\xffbytes\n"
        with pytest.raises(OSError, match="over"):
            upstream.fetch({**src, "path": "big"}, 1000, far)
        with pytest.raises(OSError, match="HTTP 302"):
            upstream.fetch({**src, "path": "moved"}, 1000, far)
        with pytest.raises(OSError, match="HTTP 404"):
            upstream.fetch({**src, "path": "gone"}, 1000, far)
        with pytest.raises(OSError, match="deadline"):
            upstream.fetch(src, 1000, upstream.time.monotonic() - 1)
        # Cut short: a declared length that never arrives is an error, not a short file (codex-1).
        with pytest.raises(OSError, match="cut short \\(3 of 10 bytes\\)"):
            upstream.fetch({**src, "path": "short"}, 1000, far)
        # Begun in time but finished late: the deadline holds across the reads (codex-2).
        start = time.monotonic()
        with pytest.raises(OSError, match="deadline"):
            upstream.fetch({**src, "path": "slow"}, 1000, start + 0.5)
        assert time.monotonic() - start < 1.5
        # One cut-short file: a copy of the other one, and why not that one (#332).
        srcs = [src, {**src, "path": "short"}]
        copy = upstream.ensure("t-9", srcs, 1 << 30)
        assert copy.files == [upstream.local(src)] and "cut short" in copy.failed[upstream.local(srcs[1])]
        copy = upstream.ensure("t-8", srcs[1:], 1 << 30)
        assert copy.path is None and copy.reason == "none of the 1 files could be fetched"
        assert list((snapshot.root() / "t-8" / ".read").iterdir()) == []
    finally:
        server.shutdown()


def no_tags(repo, object_id, deadline):
    return None


def test_ensure_writes_a_read_only_copy_of_what_it_could_fetch(env, monkeypatch):
    monkeypatch.setattr(upstream, "tag_commit", no_tags)
    srcs = upstream.parse([HM, LIB])
    files = {upstream.url(srcs[0]): b"{ config, ... }:\n", upstream.url(srcs[1]): b"def get(): ...\n"}
    seen = []
    copy = upstream.ensure("t-1", srcs, 1 << 30, fetcher=fake_fetch(files, seen))
    assert copy.path and copy.mode == "full" and copy.files == sorted(upstream.local(s) for s in srcs)
    target = os.path.join(copy.path, f"nix-community/home-manager/{C1}/modules/misc/nixpkgs.nix")
    with open(target, "rb") as f:
        assert f.read() == b"{ config, ... }:\n"
    assert not os.stat(target).st_mode & 0o222 and not os.stat(copy.path).st_mode & stat.S_IWUSR
    # Reused, not fetched again.
    assert upstream.ensure("t-1", srcs, 1 << 30, fetcher=fake_fetch({}, seen)).path == copy.path and len(seen) == 2
    # One missing file: a copy of the other, and why not that one (#332).
    part = upstream.ensure("t-2", srcs, 1 << 30, fetcher=fake_fetch({upstream.url(srcs[0]): b"x"}))
    assert part.path and part.files == [upstream.local(srcs[0])]
    assert part.failed == {upstream.local(srcs[1]): "not found at that commit (HTTP 404); nor is bbbbbbbbbbbb a "
                                                     "tag object there"}
    assert not os.path.exists(os.path.join(part.path, upstream.local(srcs[1])))
    # Reused with what it says of the missing one.
    again = upstream.ensure("t-2", srcs, 1 << 30, fetcher=fake_fetch({}))
    assert (again.path, again.files, again.failed) == (part.path, part.files, part.failed)
    # None fetched: no copy, nothing left behind.
    none = upstream.ensure("t-5", srcs, 1 << 30, fetcher=fake_fetch({}))
    assert none.path is None and none.reason == "none of the 2 files could be fetched" and len(none.failed) == 2
    assert list((snapshot.root() / "t-5" / ".read").iterdir()) == []
    # Over the total cap (or max_snapshot_bytes): the first file, not the one past the cap.
    big = {upstream.url(s): b"x" * 600 for s in srcs}
    over = upstream.ensure("t-3", srcs, 1000, fetcher=fake_fetch(big))
    assert over.files == [upstream.local(srcs[0])]
    assert over.failed[upstream.local(srcs[1])] == ("over 400 bytes (what is left of the 1000 bytes the files may take together)")
    assert upstream.ensure("t-4", srcs, 0, fetcher=fake_fetch(files)).reason.startswith("snapshots are turned off")


def test_request_pins_them_and_follow_ups_keep_them(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    with pytest.raises(ValueError, match="not a full commit id"):
        claude.request_review("codex", str(repo), base, head, upstream_sources=["o/r@main:a.py"])
    assert bus.threads(include_closed=True) == []
    t = claude.request_review("codex", str(repo), base, head, upstream_sources=[HM])["thread"]
    pinned = bus.thread(t["id"])["refs"]["upstream_sources"]
    assert pinned == upstream.parse([HM])
    with pytest.raises(ValueError, match="no upstream_sources|other upstream_sources"):
        claude.request_review("codex", str(repo), base, head)
    assert claude.request_review("codex", str(repo), base, head, upstream_sources=[HM])["thread"]["id"] == t["id"]
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (t["id"],))
    bus.post(t["id"], "codex", "ok", kind="review_verdict",
             data={"verdict": "request_changes", "base_commit_id": base, "head_commit_id": head, "findings": []})
    h2 = commit("two\n")
    with pytest.raises(ValueError, match="attach only to a new review"):
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=head, upstream_sources=[LIB])
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=head)
    assert bus.thread(t["id"])["refs"]["upstream_sources"] == pinned
    t2 = claude.request_review(None, str(repo), base, h2, reviewers=["codex", "antigravity"],
                               upstream_sources=[LIB])["thread"]
    assert bus.thread(t2["id"])["refs"]["upstream_sources"] == upstream.parse([LIB])
    d = claude.start_discussion("Which API?", peers=["codex"], upstream_sources=[LIB])["thread"]
    assert bus.thread(d["id"])["refs"]["upstream_sources"] == upstream.parse([LIB])


def test_web_search_off_refuses_the_request_and_withholds_the_copy(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    lib, first, second = library(env)
    allow(env, {"path": str(lib), "web_search": False})
    svc = Service(bus, HUMAN)
    with pytest.raises(ValueError, match=f"turns off for {lib}"):
        svc.request_review("codex", str(repo), base, head, read_repos=[str(lib)], upstream_sources=[HM])
    tid = svc.request_review("codex", str(repo), base, head, upstream_sources=[HM])["thread"]["id"]
    # Turned off since the request: nothing is fetched.
    set_repos(env, [{"path": str(repo), "web_search": False}])
    monkeypatch.setattr(upstream, "fetch", lambda *a: pytest.fail("fetched with web search off"))
    with pytest.raises(ValueError, match="turns off"):
        Service(bus, HUMAN).start_discussion("Q?", peers=["codex"], repo=str(repo), upstream_sources=[HM])
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    copy = w.upstream_copy(bus.thread(tid))
    assert copy.path is None and copy.reason == f"web search is off for {repo}"
    note = w.upstream_note(bus.thread(tid))
    assert "There is no copy (web search is off" in note and f"modules/misc/nixpkgs.nix: no copy" in note


def test_every_peer_is_told_each_file_s_path_and_reads_it(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    srcs = upstream.parse([HM, LIB])
    monkeypatch.setattr(upstream, "fetch", fake_fetch({upstream.url(s): b"src\n" for s in srcs}))
    reviewers = ["claude", "antigravity", "copilot", "codex"]
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=reviewers,
                                             upstream_sources=[HM, LIB])["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    made = [e["text"] for e in bus.events(tid, kind="snapshot") if "upstream" in e["text"]]
    assert made and made[0].startswith("copy of 2 of 2 upstream source files at ")
    path = made[0].rsplit(" at ", 1)[1]
    by = {c["agent"]: c for c in calls(env)}
    assert path in agy_reads(by["antigravity"]["argv"])
    for agent in ("claude", "copilot"):
        a = by[agent]["argv"]
        assert path in a and a[a.index(path) - 1] == "--add-dir", agent
    for agent, c in by.items():
        assert prompts.UPSTREAM_SOURCES.split("{host}")[0] in c["prompt"], agent
        assert (f"- nix-community/home-manager at commit {C1}, modules/misc/nixpkgs.nix: read it at "
                f"{path}/nix-community/home-manager/{C1}/modules/misc/nixpkgs.nix") in c["prompt"], agent
    assert not os.path.exists(path)  # removed with the thread's snapshots once no job runs


def test_a_head_build_must_name_the_feature():
    assert "upstream_sources" in headbuild.FEATURES
