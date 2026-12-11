"""#332: upstream source files are fetched one by one, so one that fails leaves the others
readable; the requester gets a notice its `wait` returns, and every peer is told, per file,
why one is missing.  An annotated tag object's id is taken at the commit it points at."""
import http.server
import json
import threading

import pytest

from agent_bus import prompts, snapshot, upstream
from agent_bus.db import SYSTEM
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_read_repos import calls
from test_review_rounds import git_repo
from test_upstream_sources_300 import fake_fetch

TAG, COMMIT, C1 = "7" * 40, "e" * 40, "a" * 40
A = f"openai/codex@{TAG}:codex-rs/a.rs"
B = f"openai/codex@{TAG}:codex-rs/b.rs"
OK = f"psf/requests@{C1}:src/requests/api.py"


def resolver(answers, asked=None):
    def resolve(repo, object_id, deadline):
        if asked is not None:
            asked.append((repo, object_id))
        got = answers.get((repo, object_id))
        if isinstance(got, OSError):
            raise got
        return got
    return resolve


def test_a_tag_object_s_files_are_fetched_at_its_commit_with_one_question(env):
    srcs = upstream.parse([A, B])
    at_commit = [{**s, "commit_id": COMMIT} for s in srcs]
    files = {upstream.url(s): s["path"].encode() for s in at_commit}
    asked = []
    copy = upstream.ensure("t-1", srcs, 1 << 30, fetcher=fake_fetch(files),
                           resolver=resolver({("openai/codex", TAG): COMMIT}, asked))
    assert copy.path and copy.failed == {} and asked == [("openai/codex", TAG)]
    # Kept where the request's pin puts it, and said which commit it is.
    assert copy.files == sorted(upstream.local(s) for s in srcs)
    assert copy.resolved == {upstream.local(s): COMMIT for s in srcs}
    with open(f"{copy.path}/openai/codex/{TAG}/codex-rs/a.rs", "rb") as f:
        assert f.read() == b"codex-rs/a.rs"
    again = upstream.ensure("t-1", srcs, 1 << 30, fetcher=fake_fetch({}), resolver=resolver({}))
    assert again.resolved == copy.resolved


def test_a_404_says_whether_the_id_may_be_a_tag_object(env):
    srcs = upstream.parse([A, OK])
    ok = {upstream.url(srcs[1]): b"x"}
    # The API can't tell: the hint, with the command that gives the commit.
    copy = upstream.ensure("t-1", srcs, 1 << 30, fetcher=fake_fetch(ok),
                           resolver=resolver({("openai/codex", TAG): OSError("api.github.com could not say "
                                                                              "whether it is a tag object (HTTP 403)")}))
    assert copy.files == [upstream.local(srcs[1])]
    why = copy.failed[upstream.local(srcs[0])]
    assert why.startswith("not found at that commit (HTTP 404); if 777777777777 is a tag's id, it may be the "
                          "annotated tag object rather than the commit: pin the commit it points at")
    assert f"`gh api repos/openai/codex/git/tags/{TAG} --jq .object.sha`" in why and "HTTP 403" in why
    # A tag object whose commit lacks the file.
    copy = upstream.ensure("t-2", srcs, 1 << 30, fetcher=fake_fetch(ok),
                           resolver=resolver({("openai/codex", TAG): COMMIT}))
    assert copy.failed[upstream.local(srcs[0])] == (
        f"777777777777 is a tag object, which points at commit {COMMIT}; the file at that commit: "
        "not found at that commit (HTTP 404)")
    assert copy.resolved == {}
    # Other failures don't ask the API.
    def boom(src, limit, deadline):
        raise OSError("HTTP 500")
    copy = upstream.ensure("t-3", srcs[:1], 1 << 30, fetcher=boom,
                           resolver=lambda *a: pytest.fail("asked the API about an HTTP 500"))
    assert copy.path is None and copy.failed == {upstream.local(srcs[0]): "HTTP 500"}


class _Api(http.server.BaseHTTPRequestHandler):
    routes: dict = {}
    seen: list = []

    def do_GET(self):  # noqa: N802
        self.seen.append((self.path, self.headers.get("Accept"), self.headers.get("Authorization")))
        code, body = self.routes.get(self.path, (404, b'{"message": "Not Found"}'))
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def tag(sha, kind, target):
    return json.dumps({"sha": sha, "object": {"type": kind, "sha": target}}).encode()


def test_tag_commit_follows_tag_objects_to_a_commit_anonymously(monkeypatch):
    assert upstream.tag_url("o/r", TAG) == f"https://api.github.com/repos/o/r/git/tags/{TAG}"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(upstream, "tag_url", lambda repo, oid: f"http://127.0.0.1:{server.server_port}/{repo}/{oid}")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    T2, T3, BLOB = "2" * 40, "3" * 40, "b" * 40
    _Api.routes = {f"/o/r/{TAG}": (200, tag(TAG, "commit", COMMIT)),
                   f"/o/r/{T2}": (200, tag(T2, "tag", TAG)),
                   f"/o/r/{T3}": (200, tag(T3, "tag", T3)),  # a loop: never followed for ever
                   f"/o/r/{BLOB}": (200, tag(BLOB, "blob", C1)),
                   f"/o/r/{C1}": (403, b'{"message": "API rate limit exceeded"}'),
                   "/o/r/" + "4" * 40: (200, tag("5" * 40, "commit", COMMIT)),  # not the object asked for
                   "/o/r/" + "6" * 40: (200, b"<html>")}
    far = upstream.time.monotonic() + 10
    try:
        assert upstream.tag_commit("o/r", TAG, far) == COMMIT
        assert upstream.tag_commit("o/r", T2, far) == COMMIT
        assert upstream.tag_commit("o/r", "9" * 40, far) is None
        with pytest.raises(OSError, match="more than 3 tags in a row"):
            upstream.tag_commit("o/r", T3, far)
        with pytest.raises(OSError, match="points at a blob, not a commit"):
            upstream.tag_commit("o/r", BLOB, far)
        with pytest.raises(OSError, match="could not say whether it is a tag object \\(HTTP 403\\)"):
            upstream.tag_commit("o/r", C1, far)
        for bad in ("4" * 40, "6" * 40):
            with pytest.raises(OSError, match="answered something other than a tag object"):
                upstream.tag_commit("o/r", bad, far)
        assert all(accept == "application/vnd.github+json" and auth is None for _, accept, auth in _Api.seen)
    finally:
        server.shutdown()


def test_the_parse_error_says_how_to_find_a_tag_s_commit():
    with pytest.raises(ValueError, match=r"REF REF\^\{\}` \(for an annotated tag, the `\^\{\}` line's id"):
        upstream.parse(["o/r@v1.0:a.py"])


def run(env, monkeypatch, files, answers, sources):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setattr(upstream, "fetch", fake_fetch(files))
    monkeypatch.setattr(upstream, "tag_commit", resolver(answers))
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    tid = Service(bus, "claude", bus.register_session("claude")).request_review(
        "codex", str(repo), base, head, upstream_sources=sources)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    return bus, tid


def later_job(bus, tid, monkeypatch):
    """A worker standing for a later job on the thread, whose notices are posted."""
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    monkeypatch.setattr(w, "cancelled", lambda: False)
    monkeypatch.setattr(w, "system", lambda body, quiet=False, **kw: bus.post(
        tid, SYSTEM, body, kind="status", data={"quiet": True} if quiet else None))
    return w


def notices(bus, tid):
    return [m for m in bus.history(tid)["messages"] if m["sender"] == SYSTEM and "UPSTREAM_SOURCES_" in m["body"]]


def test_the_requester_and_the_reviewer_hear_which_files_are_missing(env, no_spawn, monkeypatch):
    srcs = upstream.parse([A, OK])
    bus, tid = run(env, monkeypatch, {upstream.url(srcs[1]): b"def get(): ...\n"}, {("openai/codex", TAG): None},
                   [A, OK])
    assert bus.review_standings(tid)["complete"]  # the review went on with the file it has
    [n] = notices(bus, tid)
    assert not (n.get("data") or {}).get("quiet")  # ends the requester's wait
    assert n["body"].startswith("UPSTREAM_SOURCES_MISSING: 1 of 2 upstream source files could not be fetched")
    assert (f"\n- {A}: not found at that commit (HTTP 404); nor is 777777777777 a tag object there\n"
            in n["body"])
    assert OK not in n["body"]
    events = [e["text"] for e in bus.events(tid, kind="snapshot")]
    assert any(t.startswith("copy of 1 of 2 upstream source files at ") for t in events)
    assert f"no copy of upstream source file openai/codex/{TAG}/codex-rs/a.rs: not found" in "\n".join(events)
    [c] = [c for c in calls(env) if c["agent"] == "codex"]
    assert (f"- openai/codex at commit {TAG}, codex-rs/a.rs: no copy (not found at that commit (HTTP 404); "
            "nor is 777777777777 a tag object there)") in c["prompt"]
    assert f"- psf/requests at commit {C1}, src/requests/api.py: read it at " in c["prompt"]
    # A later job that finds the same says nothing new.
    w = later_job(bus, tid, monkeypatch)
    w.upstream_notice(srcs, w._make_upstream_copy(bus.thread(tid), srcs))
    assert len(notices(bus, tid)) == 1


def test_a_tag_object_s_commit_is_named_to_both(env, no_spawn, monkeypatch):
    src = upstream.parse([A])[0]
    bus, tid = run(env, monkeypatch, {upstream.url({**src, "commit_id": COMMIT}): b"fn a() {}\n"},
                   {("openai/codex", TAG): COMMIT}, [A])
    [n] = notices(bus, tid)
    assert (n.get("data") or {}).get("quiet")  # nothing is missing: routine
    assert n["body"] == ("UPSTREAM_SOURCES_RESOLVED: pinned at an annotated tag object's id, so fetched at the commit it points at (pin that "
                         f"commit next time):\n- {A}: commit {COMMIT}")
    [c] = [c for c in calls(env) if c["agent"] == "codex"]
    assert prompts.UPSTREAM_TAG.format(commit=COMMIT, tag=TAG) in c["prompt"]
    assert f"/openai/codex/{TAG}/codex-rs/a.rs (fetched at commit {COMMIT}" in c["prompt"]


def test_no_file_fetched_is_a_notice_too_with_each_reason(env, no_spawn, monkeypatch):
    big = f"psf/requests@{C1}:big.py"
    srcs = upstream.parse([OK, big])
    bus, tid = run(env, monkeypatch, {upstream.url(srcs[1]): b"x" * (upstream.MAX_FILE_BYTES + 1)}, {}, [OK, big])
    [n] = notices(bus, tid)
    assert n["body"].startswith("UPSTREAM_SOURCES_MISSING: 2 of 2 upstream source files")
    [c] = [c for c in calls(env) if c["agent"] == "codex"]
    assert "There is no copy (none of the 2 files could be fetched)" in c["prompt"]
    # Each file's own reason, with no copy at all too (codex-1).
    assert (f"src/requests/api.py: no copy (not found at that commit (HTTP 404); nor is aaaaaaaaaaaa a tag "
            "object there)") in c["prompt"]
    assert f"{C1}, big.py: no copy (over 512 KiB)" in c["prompt"]


def test_the_latest_notice_says_what_the_latest_job_found(env, no_spawn, monkeypatch):
    """A, then B, then everything, then A again: each change is told (codex-2)."""
    srcs = upstream.parse([A, OK])
    bus, tid = run(env, monkeypatch, {upstream.url(srcs[1]): b"x"}, {("openai/codex", TAG): None}, [A, OK])
    w = later_job(bus, tid, monkeypatch)

    def found(*missing):
        return snapshot.ReadCopy(repo="upstream sources", commit="", path="/x",
                                 files=[upstream.local(s) for s in srcs if s["path"] not in missing],
                                 failed={upstream.local(s): "HTTP 500" for s in srcs if s["path"] in missing},
                                 mode="full")
    first = notices(bus, tid)[-1]["body"]
    assert A in first and OK not in first
    w.upstream_notice(srcs, found("codex-rs/a.rs"))  # the same file, another reason: told
    w.upstream_notice(srcs, found(srcs[1]["path"]))
    assert OK in notices(bus, tid)[-1]["body"] and A not in notices(bus, tid)[-1]["body"]
    w.upstream_notice(srcs, found())
    last = notices(bus, tid)[-1]
    assert last["body"] == "UPSTREAM_SOURCES_FETCHED: all 2 upstream source files were fetched this time."
    assert (last.get("data") or {}).get("quiet")
    w.upstream_notice(srcs, found())  # said already
    w.upstream_notice(srcs, found("codex-rs/a.rs"))
    w.upstream_notice(srcs, found("codex-rs/a.rs"))
    bodies = [m["body"] for m in notices(bus, tid)]
    assert len(bodies) == 5 and A in bodies[-1] and bodies[-1].startswith("UPSTREAM_SOURCES_MISSING")
