"""open_page (#462, t-a6c4cf): a web page as text for a headless peer whose CLI has no page tool:
only at an address the turn was given, under a grant that ends with the turn."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bus import broker, headbuild, headsearch, mcp_server, openpage, webfetch

import test_agy_commands_17 as commands

NO_GRANT = "/dev/null"
DOC = "https://docs.example.com/guide"
GROUNDING = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/" + "AbC_-" * 20


# ------------------------------------------------------------------ the tool

CHILD = """import json, sys, time
pages = json.load(open({pages!r}))
url = json.load(sys.stdin)["url"]
open({log!r}, "a").write(url + "\\n")
if pages.get(url) == "sleep":
    time.sleep(60)
print(json.dumps(pages.get(url, {{"failed": "no such page"}})))
"""


@pytest.fixture
def web(env, tmp_path, monkeypatch):
    """A turn's grant for ``DOC``, and a stand-in for webfetch.py that serves ``pages``."""
    pages, log, child = tmp_path / "pages.json", tmp_path / "fetched", tmp_path / "child.py"
    child.write_text(CHILD.format(pages=str(pages), log=str(log)))
    monkeypatch.setattr(webfetch, "__file__", str(child))

    def serve(**more):
        pages.write_text(json.dumps({DOC: page("BODY", links=["https://docs.example.com/next"]), **more}))
    serve()
    spec = openpage.write_grant("t-abc123", "tag-1", [DOC], time.time() + 300)
    e = {openpage.SPEC_ENV: spec, "AGENT_BUS_PEER": "tag-1"}
    return SimpleNamespace(serve=serve, spec=spec, env=e, open=lambda url, part=1: openpage.call(url, part, e),
                           fetched=lambda: log.read_text().split() if log.exists() else [])


def page(*texts, url=DOC, links=(), cut=False, title="A title"):
    return {"page": {"url": url, "title": title, "cut": cut,
                     "parts": [{"text": t, "links": list(links) if i == 0 else []} for i, t in enumerate(texts)]}}


def test_a_given_page_is_read_and_its_text_is_fenced(web):
    r = web.open(DOC + "#section")
    assert (r["url"], r["part"], r["parts"], r["calls_left"]) == (DOC, 1, 1, openpage.MAX_CALLS - 1) and "cut" not in r
    first, *body, last = r["text"].split("\n")
    assert first.startswith("<page-") and last == f"</{first[1:]}" and body == ["Title: A title", "", "BODY"]
    assert web.open(DOC)["text"].split("\n")[0] != first  # not one a page could close itself
    assert openpage.opened(web.spec) == [DOC]


def test_an_address_the_peer_made_up_is_refused_before_anything_is_looked_up(web):
    for url in ("https://docs.example.com/guide?leak=SECRET", "https://docs.example.com/other", "https://docs.example.com/",
                "https://evil.example.com/guide", GROUNDING + "?x=1", GROUNDING.replace("vertexaisearch.", "x."),
                GROUNDING + "/more", "https://vertexaisearch.cloud.google.com/other/" + "a" * 40,
                "https://vertexaisearch.cloud.google.com/grounding-api-redirect/" + "a" * 1000):
        r = web.open(url)
        assert r["error"] == "PAGE_REFUSED" and "wasn't given to you" in r["message"], url
    assert web.open("https://127.0.0.1/")["error"] == web.open(None)["error"] == "PAGE_REFUSED"
    assert web.fetched() == []


def test_a_search_result_and_a_shown_link_can_be_opened(web):
    web.serve(**{GROUNDING: page("FOUND", url="https://found.example.com/a"),
                 "https://docs.example.com/next": page("NEXT", url="https://docs.example.com/next")})
    assert web.open("https://docs.example.com/next")["error"] == "PAGE_REFUSED"  # not shown yet
    r = web.open(GROUNDING)
    assert "FOUND" in r["text"] and r["url"] == "https://found.example.com/a"
    assert "FOUND" in web.open(r["url"])["text"]  # where it led, from the text already here
    web.open(DOC)
    assert "NEXT" in web.open("https://docs.example.com/next")["text"]
    assert web.fetched() == [GROUNDING, DOC, "https://docs.example.com/next"]


def test_only_the_links_of_a_part_that_was_shown_count(web):
    p = page("ONE", "TWO")
    p["page"]["parts"][1]["links"] = ["https://late.example.com/"]
    web.serve(**{DOC: p, "https://late.example.com/": page("LATE")})
    web.open(DOC)
    assert web.open("https://late.example.com/")["error"] == "PAGE_REFUSED"
    r = web.open(DOC, 2)
    assert "TWO" in r["text"] and "Title:" not in r["text"] and web.fetched() == [DOC]  # no second fetch
    assert "LATE" in web.open("https://late.example.com/")["text"]
    assert web.open(DOC, 3)["error"] == "PAGE_REFUSED"
    for part in (0, -1, True, "2", None):
        assert web.open(DOC, part)["error"] == "PAGE_REFUSED"


def test_the_links_of_a_turn_are_capped(web, monkeypatch):
    monkeypatch.setattr(openpage, "MAX_SHOWN", 3)
    web.serve(**{DOC: page("X", links=[f"https://x.example.com/{i}" for i in range(9)])})
    web.open(DOC)
    assert [web.open(f"https://x.example.com/{i}")["error"] for i in range(3)] == [
        "PAGE_FAILED", "PAGE_FAILED", "PAGE_FAILED"]
    assert web.open("https://x.example.com/3")["error"] == "PAGE_REFUSED"


def test_calls_at_once_keep_to_the_cap_and_a_pages_final_address_stays_open(web, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(openpage, "MAX_SHOWN", 5)
    g = openpage.load_grant(web.env)
    real = openpage._shown
    monkeypatch.setattr(openpage, "_shown", lambda d: (real(d), time.sleep(0.02))[0])  # widen the gap
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: openpage._show(g, [f"https://x.example.com/{i}/{j}" for j in range(3)]), range(8)))
    assert len(real(g.dir)) == 5
    web.serve(**{GROUNDING: page("FOUND", url="https://found.example.com/a")})
    assert "FOUND" in web.open(GROUNDING)["text"] and "FOUND" in web.open("https://found.example.com/a")["text"]


def test_a_record_cut_short_gives_nothing(web):
    d = Path(web.spec).parent
    (d / "shown.json").write_text('["https://x.example.com/abc", "https://x.example.com/a')
    (d / "page-1.json").write_text('{"asked": "https://x.example.com/ab", "url": "https://x.example.com/ab')
    for u in ("abc", "ab", "a"):
        assert web.open(f"https://x.example.com/{u}")["error"] == "PAGE_REFUSED"
    assert openpage.opened(web.spec) == [] and "BODY" in web.open(DOC)["text"] and openpage.opened(web.spec) == [DOC]
    assert "https://docs.example.com/next" in openpage._shown(str(d))


def test_a_fetch_ends_in_time_though_its_server_was_killed(env, tmp_path):
    src = os.path.dirname(os.path.dirname(openpage.__file__))
    slow, server = tmp_path / "slow.py", tmp_path / "server.py"
    slow.write_text(f"import sys, time; sys.path.insert(0, {os.path.join(src, 'agent_bus')!r})\nimport webfetch\n"
                    "webfetch.fetch = lambda url: time.sleep(60)\nwebfetch.main([])\n")
    spec = openpage.write_grant("t-abc123", "tag-1", [DOC], time.time() + headsearch.DEADLINE_MARGIN_S + 4)
    server.write_text(f"import sys; sys.path.insert(0, {src!r})\nfrom agent_bus import openpage, webfetch\n"
                      f"webfetch.__file__ = {str(slow)!r}\nprint(openpage.call({DOC!r}))\n")
    p = subprocess.Popen([sys.executable, str(server)], stdout=subprocess.DEVNULL,
                         env={**os.environ, openpage.SPEC_ENV: spec, "AGENT_BUS_PEER": "tag-1"})
    pids, end = Path(spec).parent / headsearch.PIDS_NAME, time.time() + 4
    while not pids.exists() and time.time() < end:
        time.sleep(0.02)
    pid = int(pids.read_text().split()[0])
    p.kill()
    p.wait()
    assert _runs(pid)
    end = time.time() + 10
    while _runs(pid) and time.time() < end:
        time.sleep(0.05)
    assert not _runs(pid)


def test_pages_and_calls_are_counted_on_disk(web, monkeypatch):
    monkeypatch.setattr(openpage, "MAX_CALLS", 4)
    web.serve(**{DOC: page("X", links=["https://x.example.com/1", "https://x.example.com/2"])})
    assert web.open(DOC)["calls_left"] == 3
    assert web.open("https://x.example.com/1")["error"] == "PAGE_FAILED"  # a failure counts
    assert web.open(DOC)["calls_left"] == 1  # read again from what is kept
    web.open("https://made.up.example.com/")
    r = web.open("https://x.example.com/2")
    assert r["error"] == "PAGE_BUDGET" and "calls" in r["message"] and len(web.fetched()) == 2


def test_every_call_may_open_a_new_page(web):
    """#488: a walk through a package's listings used up 10 pages with calls to spare."""
    level = [DOC, *(f"https://x.example.com/pkg/{'d/' * i}" for i in range(1, openpage.MAX_CALLS + 1))]
    web.serve(**{a: page("X", links=[b]) for a, b in zip(level, level[1:])})
    assert [web.open(a)["calls_left"] for a in level[:-1]] == list(range(openpage.MAX_CALLS - 1, -1, -1))
    assert web.open(level[-1])["error"] == "PAGE_BUDGET" and len(web.fetched()) == openpage.MAX_CALLS == 20


def test_a_path_under_an_opened_listing_is_still_refused_unless_shown(web):
    web.serve(**{DOC: page("X", links=["https://x.example.com/pkg/"]),
                 "https://x.example.com/pkg/": page("X", links=["https://x.example.com/pkg/src/"])})
    web.open(DOC), web.open("https://x.example.com/pkg/")
    assert web.open("https://x.example.com/pkg/src/deep/File.swift")["error"] == "PAGE_REFUSED"
    assert len(web.fetched()) == 2


def test_a_slow_page_is_stopped_with_its_process(web, monkeypatch):
    monkeypatch.setattr(openpage, "TIMEOUT_S", 1)
    web.serve(**{DOC: "sleep"})
    t0 = time.monotonic()
    assert web.open(DOC)["error"] == "PAGE_TIMEOUT" and time.monotonic() - t0 < 10
    pid = int((Path(web.spec).parent / headsearch.PIDS_NAME).read_text().split()[0])
    assert not _runs(pid)


def _runs(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_a_refusal_a_failure_and_a_broken_answer(web, monkeypatch):
    for got, code in (({"refused": "it redirects"}, "PAGE_REFUSED"), ({"failed": "HTTP 404"}, "PAGE_FAILED")):
        web.serve(**{DOC: got})
        r = web.open(DOC)
        assert r["error"] == code and next(iter(got.values())) in r["message"]
    child = Path(webfetch.__file__)
    for code in ("print('no json')", "raise SystemExit(3)", "print('x' * 200)"):
        monkeypatch.setattr(openpage, "MAX_ANSWER", 100)
        child.write_text(code)
        assert web.open(DOC)["error"] == "PAGE_FAILED"
    assert openpage.opened(web.spec) == []


def test_the_fetchs_environment_is_only_where_the_certificates_are(web, monkeypatch):
    for k in ("GH_TOKEN", "HTTPS_PROXY", "HOME", "PYTHONPATH"):
        monkeypatch.setenv(k, "x")
    for k in openpage.CA_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", "/certs.pem")
    seen = {}
    real = openpage.subprocess.Popen

    def popen(argv, **kw):
        if webfetch.__file__ in argv:  # not the `ps` a process check runs on macOS
            seen.update(argv=argv, env=kw["env"])
        return real(argv, **kw)
    monkeypatch.setattr(openpage.subprocess, "Popen", popen)
    web.open(DOC)
    assert seen == {"argv": [sys.executable, "-I", "-B", webfetch.__file__], "env": {"SSL_CERT_FILE": "/certs.pem"}}


def test_the_grant_is_checked_on_every_call(web):
    assert "error" not in web.open(DOC)
    for e in ({}, {**web.env, "AGENT_BUS_PEER": "other"}, {**web.env, openpage.SPEC_ENV: NO_GRANT},
              {openpage.SPEC_ENV: web.spec}):
        assert openpage.call(DOC, 1, e)["error"] == "PAGE_UNAVAILABLE"
    late = openpage.write_grant("t-abc123", "tag-1", [DOC], time.time() + 1)
    assert "time for pages is up" in openpage.call(DOC, 1, {**web.env, openpage.SPEC_ENV: late})["message"]
    # Another kind of grant is none of this one's, nor the other way round.
    assert headsearch.call("grep", "x", env={headsearch.SPEC_ENV: web.spec, "AGENT_BUS_PEER": "tag-1"})[
        "error"] == "SEARCH_UNAVAILABLE"
    assert openpage.revoke(web.spec) and not Path(web.spec).parent.exists()
    assert web.open(DOC)["error"] == "PAGE_UNAVAILABLE" and web.fetched() == [DOC]


def test_a_page_still_loading_when_its_grant_ends_is_stopped(web):
    import threading
    web.serve(**{DOC: "sleep"})
    out = []
    t = threading.Thread(target=lambda: out.append(web.open(DOC)))
    t.start()
    end = time.time() + 10
    while not web.fetched() and time.time() < end:
        time.sleep(0.02)
    assert openpage.revoke(web.spec)
    t.join(10)
    assert out[0]["error"] == "PAGE_UNAVAILABLE"


def test_a_dead_workers_grant_is_swept(web):
    gone = subprocess.Popen(["sleep", "30"])
    left = openpage.write_grant("t-abc123", "tag-1", [DOC], time.time() + 300, owner=gone.pid)
    gone.kill()
    gone.wait()
    assert headsearch.sweep() == [] and openpage.sweep() == [os.path.dirname(left)]
    assert "error" not in web.open(DOC)


def test_a_whole_result_fits_agys_limit(web):
    # agy saves a tool's result over about 10 KB to a file.
    long = "https://docs.example.com/" + "a" * (webfetch.MAX_URL - 25)
    for ch in ("x", "\u00e9", "\U0001f600", "\"", "\\"):
        text = ch * 100_000
        _, parts, _ = webfetch.read(text, "text", long)
        web.serve(**{DOC: {"page": {"url": long, "title": "\u00e9" * webfetch.MAX_TITLE, "cut": True, "parts": parts[:1]}}})
        spec = openpage.write_grant("t-abc123", "tag-1", [DOC], time.time() + 300)
        r = openpage.call(DOC, 1, {**web.env, openpage.SPEC_ENV: spec})
        assert "cut" in r and len(json.dumps(r, indent=2, ensure_ascii=False).encode()) < 9_500


# ------------------------------------------------------------------ which addresses are given

def test_an_address_the_peer_brought_in_is_never_given_back_to_it():
    a, b, c = (f"https://{x}.example.com/" for x in "abc")
    assert openpage.given([(False, f"see {a}"), (True, f"{a} and {b}"), (False, f"you said {b}, and {c}")]) == [a, c]
    # Nor with an end that its own message left open.
    assert openpage.given([(True, "at https://x.example.com/secret_, now"),
                           (False, "it opened <https://x.example.com/secret_>")]) == []
    assert openpage.given([(False, " ".join(f"https://x.example.com/{i}" for i in range(600)))])[0].endswith("/100")


# ------------------------------------------------------------------ the server

@pytest.mark.parametrize("env_, tools", [
    ({}, None), ({openpage.SPEC_ENV: "/x"}, {"open_page"}),
    ({openpage.SPEC_ENV: "/x", headsearch.SPEC_ENV: "/y"}, {"open_page", "search_head"}),
    ({openpage.SPEC_ENV: "/x", broker.SPEC_ENV: "/y"}, {"open_page", "run_in_copy"}),
    ({headsearch.SPEC_ENV: "/y"}, {"search_head"}), ({broker.SPEC_ENV: "/y"}, {"run_in_copy"})])
def test_the_server_has_the_turns_tools_and_no_other(env, monkeypatch, env_, tools):
    for k, v in env_.items():
        monkeypatch.setenv(k, v)
    assert "open_page" not in commands.tool_names(env)  # never a user's own session
    monkeypatch.setenv("AGENT_BUS_PEER", "tag-1")
    names = commands.tool_names(env)
    assert names == tools if tools else "open_page" not in names


def test_the_tool_through_the_server(web, env, monkeypatch):
    for k, v in web.env.items():
        monkeypatch.setenv(k, v)
    srv = mcp_server.build("antigravity", bus=env["bus"])
    got = asyncio.run(srv.call_tool("open_page", {"url": DOC}))
    assert "BODY" in str(got) and "calls_left" in str(got)
    assert openpage.FEATURE in json.loads(headbuild.info())["features"]


def test_page_check_is_a_command(capfd):
    from agent_bus import cli
    assert cli.main(["page-check"]) == 0 and all(json.loads(capfd.readouterr().out).values())
