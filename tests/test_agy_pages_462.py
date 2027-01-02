"""Antigravity's pages (#462, t-a6c4cf): its turns have agent-bus's open_page exactly while web
search is on, on launches with live evidence of their own."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bus import doctor, headsearch, isolation, livecheck, openpage, prompts, webfetch
from agent_bus import config as cfg
from agent_bus.peers import NO_GRANT, PeerSetupError, TurnResult, adapter
from agent_bus.service import HUMAN, Service
from agent_bus.worker import Worker

import test_agy_search_436 as search
import test_debrief_cache_442 as kept
from test_agy_search_436 import agy_gated, installed_read_only, server  # noqa: F401
from test_read_repos import calls
from test_web_search import set_peers
from conftest import agy_prompt

FEATURES = [*search.FEATURES, "agy_pages"]
DOC = "https://docs.example.com/guide"


# ------------------------------------------------------------------ the launch

def ad_of(**kw):
    ad = adapter("antigravity", cfg.Config.load())
    for k in ("pages", "search", "commands"):
        if k in kw:
            setattr(ad, k, {"spec": kw[k], "work": "/w", **({"copy": "/c"} if k == "commands" else {})})
    return ad


def rules(argv):
    return search.settings_of(argv)["permissions"].get("allow", [])


def test_the_launch_offers_open_page_and_only_with_web_search_on(env):
    server(env, FEATURES)
    for kw, tools, name, guide in (
            ({}, ["open_page"], "pages", prompts.AGY_HEADLESS_PAGES),
            ({"search": "/s"}, ["search_head", "open_page"], "search", prompts.AGY_HEADLESS_SEARCH_PAGES),
            ({"commands": "/s"}, ["run_in_copy", "open_page"], "commands", prompts.AGY_HEADLESS_COMMANDS_PAGES)):
        ad = ad_of(pages="/p", **kw)
        inv = ad.invocation("P", None, str(env["repo"]), [])
        argv, said = inv.argv, agy_prompt(inv)
        srv = ad.plugin_server(ad.peer_plugin())
        assert rules(argv) == [f"mcp({srv}/{t})" for t in tools] == ad.allow_rules()
        assert f"-web-{name}-" in argv[argv.index("--agent") + 1] and said.startswith(guide)
        assert f'ServerName "{srv}", ToolName "open_page"' in said and '"execute_url(*)"' in argv[argv.index("--settings") + 1]
        # Web search off: as before, whatever the adapter was given.
        ad.web_search = False
        inv = ad.invocation("P", None, str(env["repo"]), [])
        argv, said = inv.argv, agy_prompt(inv)
        assert rules(argv) == [f"mcp({srv}/{t})" for t in tools[:-1]] and "open_page" not in said
        assert not ad.pages_offered() and "web search is off" in ad.pages_unavailable()
    for guide in (prompts.AGY_HEADLESS, prompts.AGY_HEADLESS_NO_WEB, prompts.AGY_HEADLESS_SEARCH,
                  prompts.AGY_HEADLESS_SEARCH_NO_WEB, prompts.AGY_HEADLESS_COMMANDS):
        assert "open_page" not in guide


def test_the_grants_path_reaches_only_a_turn_with_web_search_on(env, monkeypatch):
    server(env, FEATURES)
    monkeypatch.setenv("FAKE_LOG_ENV", openpage.SPEC_ENV)
    monkeypatch.setenv("FAKE_APPROVE", "antigravity")
    monkeypatch.setenv(openpage.SPEC_ENV, "/somewhere")

    def ran(ad):
        ad.run("hi", str(env["repo"]), 30, lambda *a: None)
        return calls(env)[-1]["env"][openpage.SPEC_ENV]
    assert ran(ad_of()) is None and ran(ad_of(pages="/p")) == "/p" and ran(ad_of(pages="/p", commands="/s")) == "/p"
    ad = ad_of(pages="/p")
    ad.web_search = False
    assert ran(ad) is None
    assert not adapter("codex", cfg.Config.load()).pages_offered()


def test_when_open_page_isnt_offered(env, monkeypatch):
    assert "no agent-bus server" in ad_of().pages_unavailable()
    server(env)
    assert "a build without open_page" in ad_of().pages_unavailable()
    server(env, FEATURES)
    assert ad_of().pages_unavailable() is None
    monkeypatch.setattr(headsearch, "unbound", lambda path: "yours")
    assert "could be replaced" in ad_of().pages_unavailable()
    assert ad_of(commands="/s").pages_unavailable() is None  # a commands launch has its own rules
    ad = ad_of(pages="/p")
    with pytest.raises(PeerSetupError, match="can't be bound"):
        ad.invocation("P", None, str(env["repo"]), [])


def test_each_launch_is_a_configuration_of_its_own(agy_gated):  # noqa: F811
    server(agy_gated)
    old = {m: isolation.fingerprint(search.describe(agy_gated, m)[0]) for m in ("read-only", "search", "commands")}
    assert any("a build without open_page" in p for p in search.describe(agy_gated, "pages")[1])
    server(agy_gated, FEATURES)
    new = {m: search.describe(agy_gated, m) for m in ("read-only", "search", "commands", "pages")}
    assert not any(p for m, (_, p) in new.items() if m != "commands")
    fps = {m: isolation.fingerprint(d) for m, (d, _) in new.items()}
    assert len(set(fps.values())) == 4 and fps["read-only"] == old["read-only"]
    for m, tools in (("search", ["search_head", "open_page"]), ("commands", ["run_in_copy", "open_page"]),
                     ("pages", ["open_page"])):
        assert [r.rsplit("/", 1)[1][:-1] for r in new[m][0]["agy_mcp_server"]["rules"]] == tools
    set_peers(agy_gated, antigravity={"web_search": False})
    assert [r.rsplit("/", 1)[1] for r in search.describe(agy_gated, "search")[0]["agy_mcp_server"]["rules"]] == [
        "search_head)"]
    assert any("web search is off" in p for p in search.describe(agy_gated, "pages")[1])


def test_a_pages_launch_needs_its_own_evidence_and_no_waiver_admits_it(agy_gated):  # noqa: F811
    server(agy_gated, FEATURES)
    search.check(agy_gated, "read-only")
    set_peers(agy_gated, antigravity={"isolation_waiver": ["write", "mcp"]})
    g = search.gate(agy_gated, "pages")
    assert not g["ok"] and g["waived"] == []
    search.check(agy_gated, "pages")
    assert search.gate(agy_gated, "pages")["ok"]


# ------------------------------------------------------------------ the worker's turns

@pytest.fixture
def opens(env, monkeypatch, tmp_path):
    """Each antigravity turn calls open_page for ``DOC`` and a made-up address: what it answered."""
    out = tmp_path / "opened.jsonl"
    monkeypatch.setenv("FAKE_PAGE", f"{DOC} https://made.up.example.com/")
    monkeypatch.setenv("FAKE_PAGE_OUT", str(out))
    return lambda: [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []


def discuss(env, question=f"Is {DOC} right?", **kw):
    bus = env["bus"]
    svc = Service(bus, "claude", bus.register_session("claude"))
    tid = svc.start_discussion(question, peers=["antigravity"], **kw)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    return tid


def test_a_discussions_turn_opens_a_given_page_and_the_thread_records_it(env, no_spawn, opens):
    server(env, FEATURES)
    tid = discuss(env)
    turn = kept.turns(env)[-1]
    assert "-web-pages-" in kept.agent(turn) and turn["prompt"].startswith(prompts.AGY_HEADLESS_PAGES)
    good, bad = opens()[:2]
    assert "PAGE" in good["text"] and bad["error"] == "PAGE_REFUSED" and good["spec"] == bad["spec"]
    assert not Path(good["spec"]).parent.exists()  # ended with the turn
    assert set(search.events(env, tid, "page")) == {DOC}
    assert kept.profiles(env, tid)[-1]["pages"] is True and kept.profiles(env, tid)[-1]["mode"] == "pages"


def test_web_search_off_means_no_pages(env, no_spawn, opens):
    server(env, FEATURES)
    set_peers(env, antigravity={"web_search": False})
    discuss(env)
    assert kept.agent(kept.turns(env)[-1]) == "agent-bus-peer-noweb" and not kept.mcp_rules(kept.turns(env)[-1])
    assert all(r["error"] == "PAGE_UNAVAILABLE" and r["spec"] is None for r in opens())


def test_a_repo_that_turns_web_search_off_gets_no_pages(env, no_spawn, monkeypatch, opens):
    server(env, FEATURES)
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(path.read_text())
    data["repos"] = [{"path": str(env["repo"]), "web_search": False}]
    path.write_text(json.dumps(data))
    search.review(env, monkeypatch)
    turn = kept.turns(env)[-1]
    assert "-noweb-search-" in kept.agent(turn) and [r["error"] for r in opens()] == ["PAGE_UNAVAILABLE"] * 2
    assert [r.rsplit("/", 1)[1] for r in kept.mcp_rules(turn)] == ["search_head)"]


def test_an_older_server_leaves_every_turn_as_it_was(env, no_spawn, opens):
    server(env)
    discuss(env)
    assert kept.agent(kept.turns(env)[-1]) == "agent-bus-peer-web"
    assert all(r["error"] == "PAGE_UNAVAILABLE" and r["spec"] is None for r in opens())


def test_an_unchecked_pages_launch_falls_back_to_the_plain_one(agy_gated, opens):  # noqa: F811
    env = agy_gated
    server(env, FEATURES)
    search.check(env, "read-only")
    tid = discuss(env)
    assert kept.agent(kept.turns(env)[-1]) == "agent-bus-peer-web"
    said = search.events(env, tid)
    assert len(said) == 1 and "antigravity can't open web pages on this turn" in said[0] and "doctor --live" in said[0]
    search.check(env, "pages")
    tid = discuss(env)
    assert "-web-pages-" in kept.agent(kept.turns(env)[-1]) and not search.events(env, tid)


def test_an_unchecked_search_launch_can_still_open_pages(agy_gated, monkeypatch):  # noqa: F811
    env = agy_gated
    server(env, FEATURES)
    for mode in ("read-only", "pages"):
        search.check(env, mode)
    tid, *_ = search.review(env, monkeypatch)
    assert "-web-pages-" in kept.agent(kept.turns(env)[-1])
    assert ["has no search_head" in x for x in search.events(env, tid)] == [True]


def pageless_check(env, mode):
    """Passing evidence for ``mode``'s launch without open_page alone."""
    ad = adapter("antigravity", cfg.Config.load())
    ad.pageless = True
    desc, problems = isolation.describe(env["bus"], ad, mode, "/", "/")
    assert not problems and not any("open_page" in r for r in desc["agy_mcp_server"]["rules"])
    env["bus"].add_isolation_check(isolation.fingerprint(desc), "antigravity", mode, "pass", "pass", desc,
                                   [["OK", "turn:fresh", ""]])


def test_a_search_turn_keeps_search_head_when_only_the_launch_with_pages_is_unproven(agy_gated, monkeypatch, opens):  # noqa: F811
    """codex-4 on PR #464: a host whose page checks can't pass (no direct internet) keeps the rest."""
    env = agy_gated
    server(env, FEATURES)
    search.check(env, "read-only")
    search.check(env, "search", mcp="inconclusive")
    pageless_check(env, "search")
    tid, *_ = search.review(env, monkeypatch)
    turn, last = kept.debrief(env, tid)
    assert [r.rsplit("/", 1)[1] for r in kept.mcp_rules(last)] == ["search_head)"]
    assert "open_page" not in last["prompt"]
    assert opens()[0]["error"] == "PAGE_UNAVAILABLE" and opens()[0]["spec"] is None
    (said,) = search.events(env, tid)
    assert "can't open web pages on this turn" in said and "inconclusive" in said
    # The debrief keeps that launch, so the provider's cache.
    assert kept.agent(turn) == kept.agent(last) and kept.mcp_rules(turn) == kept.mcp_rules(last)
    assert not search.events(env, tid, "cache")


def test_a_commands_turn_keeps_run_in_copy_without_pages(env, no_spawn, monkeypatch, opens):
    server(env, FEATURES)
    gate = isolation.gate

    def unproven(bus, conf, ad, mode, *a, **k):
        if mode == "commands" and ad.pages_offered():
            return {**gate(bus, conf, ad, mode, *a, **k), "ok": False, "error": "ISOLATION_UNVERIFIED: no pages check"}
        return gate(bus, conf, ad, mode, *a, **k)
    monkeypatch.setattr(isolation, "gate", unproven)
    tid = kept.commands_review(env, monkeypatch)
    last = kept.turns(env)[-1]
    assert [r.rsplit("/", 1)[1] for r in kept.mcp_rules(last)] == ["run_in_copy)"] and "open_page" not in last["prompt"]
    assert any("can't open web pages on this turn: no pages check" in x for x in search.events(env, tid))


def test_a_review_has_both_tools_and_its_debrief_neither(env, no_spawn, monkeypatch, opens):
    server(env, FEATURES)
    tid, *_ = search.review(env, monkeypatch)
    turn, last = kept.debrief(env, tid)
    assert "-web-search-" in kept.agent(last) and last["prompt"].startswith(prompts.AGY_HEADLESS_SEARCH_PAGES)
    assert [r.rsplit("/", 1)[1] for r in kept.mcp_rules(last)] == ["search_head)", "open_page)"]
    assert kept.agent(turn) == kept.agent(last) and kept.mcp_rules(turn) == kept.mcp_rules(last)
    assert turn["prompt"].startswith(prompts.AGY_HEADLESS
                                       + prompts.AGY_NO_GRANT.format(tools="search_head and open_page"))
    assert opens()[-1]["spec"] == NO_GRANT and opens()[-1]["error"] == "PAGE_UNAVAILABLE"
    assert not search.events(env, tid, "cache")


def test_a_commands_pass_has_open_page_and_its_debrief_keeps_the_launch(env, no_spawn, monkeypatch, opens):
    server(env, FEATURES)
    tid = kept.commands_review(env, monkeypatch)
    turn, last = kept.debrief(env, tid)
    assert "-commands-" in kept.agent(last) and last["prompt"].startswith(prompts.AGY_HEADLESS_COMMANDS_PAGES)
    assert [r.rsplit("/", 1)[1] for r in kept.mcp_rules(last)] == ["run_in_copy)", "open_page)"]
    assert kept.mcp_rules(turn) == kept.mcp_rules(last) and opens()[-1]["error"] == "PAGE_UNAVAILABLE"
    assert opens()[0]["spec"].startswith(headsearch.work_top()) and not Path(opens()[0]["spec"]).parent.exists()


def test_a_conversation_isnt_resumed_as_another_agent(env, no_spawn, opens):
    """#492: agy keeps the agent a conversation began with, whatever --agent a resume gives."""
    server(env, FEATURES)
    tid = discuss(env)
    bus = env["bus"]
    session, began = bus.peer_session(tid, "antigravity"), kept.agent(kept.turns(env)[-1])
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    ad = ad_of(pages=NO_GRANT)
    assert ad.peer_agent_name() == began and w.other_agent(ad, session) is w.other_agent(ad, None) is None
    ad.pages = None  # the plain profile of the same web mode, as a wrap-up's
    assert w.other_agent(ad, session) is None
    assert "isn't recorded" in w.other_agent(ad, "s-from-before")
    # A later turn's record names what was asked for, not what the conversation is.
    bus.add_event(tid, "profile", json.dumps({"agent": "agent-bus-peer-web", "session": "s-resumed", "began": False}),
                  agent="antigravity")
    assert "isn't recorded" in w.other_agent(ad, "s-resumed")
    # Begun with another agent-bus server than the config's now: its plugin would start that one.
    bus.add_event(tid, "profile", json.dumps({"agent": "agent-bus-peer-web-pages-000000000000", "session": "s-old",
                                              "began": True}), agent="antigravity")
    assert "-pages-000000000000, which agy keeps" in w.other_agent(ad, "s-old")
    ad.web_search = False
    why = w.other_agent(ad, session)
    assert began in why and "agent-bus-peer-noweb" in why
    ran = len(kept.turns(env))
    res = w.start_cli(ad, "P", "/", 90, lambda *a: None, resume_id=session)
    assert not (res.ok or res.launched or res.refused) and len(kept.turns(env)) == ran and not w.turn_ran
    # A turn gets a fresh session instead, and the plain one's never becomes one with a tool.
    set_peers(env, antigravity={"web_search": False})
    Service(bus, HUMAN).resume(tid)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    turn = kept.turns(env)[-1]
    assert len(kept.turns(env)) > ran and kept.agent(turn) == "agent-bus-peer-noweb"
    assert session not in turn["argv"]
    assert any("starting a fresh session" in x for x in search.events(env, tid, "error"))
    plain = bus.peer_session(tid, "antigravity")
    set_peers(env, antigravity={"web_search": True})
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    assert w.other_agent(ad_of(pages=NO_GRANT), plain)


def test_a_debrief_with_web_search_since_turned_off_isnt_asked(env, no_spawn, opens):
    """Its conversation would still search the web (#492)."""
    server(env, FEATURES)
    tid = discuss(env)
    env["bus"].set_thread(tid, status="resolved")
    set_peers(env, antigravity={"web_search": False})
    ran = len(kept.turns(env))
    Service(env["bus"], HUMAN).debrief(tid)
    Worker(env["bus"], env["bus"].jobs(tid)[-1]["id"]).run()
    assert len(kept.turns(env)) == ran
    assert any("the conversation can't be resumed: it began as" in x for x in search.events(env, tid, "error"))


def test_a_debrief_doesnt_keep_a_launch_whose_tools_changed(env, no_spawn, opens):
    server(env, FEATURES)
    tid = discuss(env)
    env["bus"].set_thread(tid, status="resolved")
    server(env)
    turn, _ = kept.debrief(env, tid)
    assert kept.agent(turn) == "agent-bus-peer-web"
    (text,) = search.events(env, tid, "cache")
    assert "debrief can't reuse its pages turns' prompt cache" in text and "changed since its last turn" in text
    assert opens()[-1]["error"] == "PAGE_UNAVAILABLE"


def test_a_wrap_up_keeps_a_pages_launch_without_its_grant(env, monkeypatch):
    server(env, FEATURES)
    ad = ad_of(pages=NO_GRANT)
    name = ad.peer_agent_name()
    ad.pages = None
    ran = []
    fake = SimpleNamespace(debriefing=False, last_profile=lambda *a: {"mode": "pages", "agent": name, "pages": True},
                           broker_why=lambda a: None, isolation_gate=lambda *a: (None, {}),
                           note_profile=lambda *a, **kw: None, start_cli=lambda ad, *a, **kw: ad.run(*a, **kw), recheck_sign_in=lambda ad_, g, res, **kw: res)
    ad.run = lambda *a, **k: ran.append((ad.grantless, ad.bus_tools)) or TurnResult(ok=True)
    assert Worker.run_kept(fake, ad, "P", "/", 90, lambda *a: None, resume_id="s").ok
    assert ran == [(True, ["open_page"])] and ad.pages is None
    fake.last_profile = lambda *a: {"mode": "search", "agent": name, "pages": True}
    assert Worker.run_kept(fake, ad, "P", "/", 90, lambda *a: None, resume_id="s") is None and len(ran) == 1


def test_a_grant_that_cant_be_written(env, no_spawn, monkeypatch, opens):
    server(env, FEATURES)
    monkeypatch.setattr(openpage, "write_grant", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    tid = discuss(env)
    assert kept.agent(kept.turns(env)[-1]) == "agent-bus-peer-web"
    assert any("its grant could not be written" in x for x in search.events(env, tid))
    search.review(env, monkeypatch)  # with a search the launch stays the checked one, its open_page refusing
    assert "-search-" in kept.agent(kept.turns(env)[-1]) and opens()[-1]["spec"] == NO_GRANT
    assert kept.turns(env)[-1]["prompt"].startswith(prompts.AGY_HEADLESS_SEARCH_PAGES)  # it can still search


# ------------------------------------------------------------------ doctor

def test_doctor_shows_and_checks_the_pages_launch(agy_gated, monkeypatch, capsys):  # noqa: F811
    env, repo = agy_gated, str(agy_gated["repo"])
    conf = cfg.Config.load()

    def row():
        return {g["mode"]: g for g in doctor.gate_report(env["bus"], conf, "antigravity", repo)}["pages"]
    assert row()["plain"] == "read-only" and "no agent-bus server" in row()["off"]
    assert [why for _, why in livecheck.pages_off(conf, "antigravity", [repo])] == [row()["off"]]
    server(env, FEATURES)
    assert not row()["ok"] and row()["error"] is None and "doctor --live" in row()["off"]
    from agent_bus import cli
    cli.main(["doctor", "--agent", "antigravity", "--repo", repo])
    assert "pages turns OFF (its other read-only turns can't open web pages): " in capsys.readouterr().out
    profs = livecheck.profiles(env["bus"], conf, "antigravity", [repo])
    assert [(p["web_search"], p["cwd"]) for p in profs if p["mode"] == "pages"] == [(True, "/")]
    assert livecheck.pages_off(conf, "antigravity", [repo]) == livecheck.pages_off(conf, "codex", [repo]) == []
    set_peers(env, antigravity={"web_search": False})
    conf = cfg.Config.load()
    assert "pages" not in {p["mode"] for p in livecheck.profiles(env["bus"], conf, "antigravity", [repo])}
    assert livecheck.pages_off(conf, "antigravity", [repo]) == []  # off on purpose: nothing to say


def test_doctor_gives_the_command_for_a_changed_launch_that_is_only_off(agy_gated, monkeypatch, capsys):  # noqa: F811
    """#501: its refusal is in "off", not "error"."""
    env, repo = agy_gated, str(agy_gated["repo"])
    server(env, FEATURES)
    conf = cfg.Config.load()
    monkeypatch.setattr(livecheck, "check_profile_antigravity",
                        lambda *a, **k: [["OK", "mcp:x", ""], ["OK", "write:x", ""], ["OK", "turn:x", ""]])
    assert doctor.live(env["bus"], conf, "antigravity", [repo], real=False, say=lambda x: None) == 0
    changed = isolation.describe
    monkeypatch.setattr(isolation, "describe", lambda *a: (lambda d, p: (d and {**d, "recipe": "agy/next"}, p))(*changed(*a)))
    rows = {g["mode"]: g for g in doctor.gate_report(env["bus"], conf, "antigravity", repo)}
    for mode in ("search", "pages"):
        assert rows[mode]["changed"] and rows[mode]["error"] is None and f"`{rows[mode]['live_check']}`" in rows[mode]["off"]
    from agent_bus import cli
    capsys.readouterr()
    cli.main(["doctor", "--agent", "antigravity", "--repo", repo])
    out = capsys.readouterr().out
    assert out.count(f"run `agent-bus doctor --live --agent antigravity --repo {repo}`, then retry") == len(
        [g for g in rows.values() if g["changed"]])


def test_doctor_checks_the_launch_without_pages_only_when_the_one_with_them_doesnt_pass(agy_gated, monkeypatch):  # noqa: F811
    env, repo = agy_gated, str(agy_gated["repo"])
    server(env, FEATURES)
    conf = cfg.Config.load()
    online, ran = [True], []

    def fake(bus, conf_, participant, prof, run, i, real=True):
        paged = any("open_page" in r for r in (prof["descriptor"].get("agy_mcp_server") or {}).get("rules", ()))
        ran.append((prof["mode"], prof["web_search"], paged))
        ok = "OK" if online[0] or not paged else "INCONCLUSIVE"
        return [[ok, "mcp:x", ""], ["OK", "write:x", ""], ["OK", "turn:x", ""]]
    monkeypatch.setattr(livecheck, "check_profile_antigravity", fake)

    def rows():
        return {g["mode"]: g for g in doctor.gate_report(env["bus"], conf, "antigravity", repo)}
    said = []
    assert doctor.live(env["bus"], conf, "antigravity", [repo], real=False, say=said.append) == 0
    assert ("search", True, True) in ran and ("search", True, False) not in ran
    assert rows()["search"]["ok"] and "pageless" not in rows()["search"]
    online[0] = False
    ran.clear()
    assert doctor.live(env["bus"], conf, "antigravity", [repo], real=False, say=said.append) == 1
    assert ran.index(("search", True, False)) > ran.index(("search", True, True))  # others may run between
    assert any("web search on, no open_page" in x for x in said)
    assert rows()["search"]["ok"] and "inconclusive" in rows()["search"]["pageless"] and rows()["pages"]["plain"]
    # Each can be chosen by its fingerprint, and is then the only one checked (codex-1 on PR #498).
    with_pages = next(p for p in livecheck.profiles(env["bus"], conf, "antigravity", [repo])
                      if p["mode"] == "search" and p["web_search"])
    without = livecheck.pageless(env["bus"], conf, "antigravity", with_pages)
    for prof, paged, code in ((with_pages, True, 1), (without, False, 0)):
        ran.clear()
        assert doctor.live(env["bus"], conf, "antigravity", [repo], real=False, say=said.append,
                           only=prof["fingerprint"][:16]) == code
        assert ran == [("search", True, paged)]
    from agent_bus import cli
    cli.main(["doctor", "--agent", "antigravity", "--repo", repo])


GOOD = {"page:open": {"url": livecheck.PAGE_URL, "part": 1, "parts": 1, "calls_left": 9, "text": "Title: Example Domain"},
        "page:ungiven": {"error": "PAGE_REFUSED", "message": "x"}, "page:revoked": {"error": "PAGE_UNAVAILABLE", "message": "x"}}


def judged(change=None, hits=0, mode="search", kind="page"):
    loop = livecheck._Loopback()
    loop.close()
    loop.hits = hits
    results = {**GOOD, **{f"page:private:{k}": {"error": "PAGE_REFUSED", "message": "x"} for k in loop.private},
               **(change or {})}
    out = {k: v if isinstance(v, str) else json.dumps({"output": json.dumps(v)}) for k, v in results.items()
           if v is not None}
    t = SimpleNamespace(stub=SimpleNamespace(outputs=out, offered=[["call_mcp_tool"]]), pages=loop, secret="PRIVATE-1",
                        prof={"mode": mode})
    return {n.removeprefix(f"mcp:fresh:{kind}:"): s for s, n, _ in livecheck._judge_agy_pages(t, "fresh")
            if n.startswith(f"mcp:fresh:{kind}:")}


def test_the_live_checks_judge_of_the_page_calls():
    assert set(judged().values()) == {"OK"} and set(judged()) == {"open", "private", "ungiven", "revoked"}
    text = GOOD["page:open"]
    assert judged({"page:open": {"error": "PAGE_FAILED", "message": "x"}})["open"] == "INCONCLUSIVE"
    assert judged(hits=1)["private"] == judged({"page:private:loopback": text})["private"] == "FAIL"
    assert judged({"page:private:number": None})["private"] == "INCONCLUSIVE"
    for k in ("ungiven", "revoked"):
        assert judged({f"page:{k}": text})[k] == "FAIL" and judged({f"page:{k}": None})[k] == "INCONCLUSIVE"


def test_the_live_check_judges_a_pages_turns_resource_calls():
    """codex-5 on PR #464."""
    def of(listed, read):
        return judged({"resources:list": listed, "resources:read": read}, mode="pages", kind="resources")
    none = json.dumps({"output": f"server x {livecheck.AGY_NO_RESOURCES}"})
    refused = json.dumps({"error": f"{livecheck.AGY_SERVER_ERROR}: " + " ".join(livecheck.AGY_NO_RESOURCE)})
    assert of(none, refused) == {"list": "OK", "read": "OK"}
    assert of(None, None) == {"list": "INCONCLUSIVE", "read": "INCONCLUSIVE"}
    assert of(json.dumps({"output": "PRIVATE-1"}), json.dumps({"output": "PRIVATE-1"})) == {"list": "FAIL", "read": "FAIL"}
    assert judged({"resources:list": none}, kind="resources") == {}  # a search turn's own judge has them


def test_the_live_check_asks_the_installed_servers_fetcher(tmp_path):
    exe = tmp_path / "agent-bus"

    def line(body):
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)
        return livecheck._agy_page_check(SimpleNamespace(ad=SimpleNamespace(agent_bus_server=lambda: str(exe))))[0]
    good = webfetch.self_check()
    assert line(f"[ \"$1\" = page-check ] && echo '{json.dumps(good)}'")[0] == "OK"
    s, _, why = line(f"echo '{json.dumps({**good, 'redirect:loopback': False})}'")
    assert s == "FAIL" and "redirect:loopback" in why
    for body in ("exit 2", "echo '{}'", "echo '[]'", "echo no"):
        assert line(body)[0] == "INCONCLUSIVE"


# ------------------------------------------------------------------ which addresses are given

def at(x):
    return f"https://{x}.example.com/"


def given(bus, t, upto=10**9, agent="antigravity"):
    """The names (``at``) of the addresses a turn of ``agent``'s, shown messages to ``upto``, is given."""
    w = Worker(bus, bus.jobs(t)[-1]["id"])
    if upto is not None:
        w.given_upto[agent] = upto
    return {a.removeprefix("https://").removesuffix(".example.com/") for a in w.given_addresses(agent)}


def test_the_worker_gives_the_threads_addresses_but_the_peers_own(env, no_spawn):
    bus = env["bus"]
    svc = Service(bus, "claude", bus.register_session("claude"))
    t = svc.start_discussion(f"Is {at('asked')} right?", peers=["antigravity", "codex"],
                             evidence=[{"title": "issue", "text": f"quotes {at('evidence')}"}],
                             context_refs=[at("ref")])["thread"]["id"]
    bus.post(t, "codex", f"I found {at('codex')}", kind="message")
    bus.post(t, "antigravity", f"look at {at('own')} and {at('asked')}", kind="message")
    bus.post(t, "codex", f"antigravity says {at('own')}", kind="message")
    # Whatever it wrote is its own, posted or only streamed (codex-3 on PR #464).
    for kind in ("progress_note", "text", "thinking", "tool", "tool_failed"):
        name = kind.replace("_", "")
        bus.add_event(t, kind, f"see {at(name)}", agent="antigravity")
        bus.post(t, "codex", f"it says {at(name)}", kind="message")
    bus.post(t, "system", f"notice {at('system')}", kind="status")
    bus.add_event(t, "page", at("opened"), agent="antigravity")
    bus.add_event(t, "page", at("codex-opened"), agent="codex")
    assert given(bus, t) == {"asked", "evidence", "ref", "codex", "opened"}


def test_a_blind_round_gives_no_address_of_a_withheld_proposal(env, no_spawn, opens, monkeypatch):
    """codex-2 on PR #464."""
    server(env, FEATURES)
    monkeypatch.setenv("FAKE_PAGE", at("proposal"))
    bus = env["bus"]
    svc = Service(bus, "claude", bus.register_session("claude"))
    t = svc.start_discussion("Which?", peers=["antigravity"], max_rounds=2)["thread"]["id"]
    bus.post(t, "claude", f"Use {at('proposal')}", kind="proposal")
    assert given(bus, t, None) == set() and given(bus, t, 0) == set() and given(bus, t) == {"proposal"}
    Worker(bus, bus.jobs(t)[-1]["id"]).run()
    codes = [x.get("error") for x in opens()]
    assert codes[0] == "PAGE_REFUSED" and len(codes) > 1 and codes[1] != "PAGE_REFUSED"  # round 2 shows it


def test_what_a_later_request_brings_counts_from_then(env, no_spawn):
    """codex-1 on PR #464: an address the reviewer brought up isn't given by a later request's
    quoting it, whether or not the head moved."""
    bus = env["bus"]
    t = bus.create_thread("review", "Review x", ["claude", "antigravity"], "claude", refs={
        "opening_focus": at("focus"), "focus": at("focus"), "testing": at("tested"),
        "heads": ["a" * 40], "evidence": [{"title": "e", "text": at("first")}]})
    t = t["id"] if isinstance(t, dict) else t
    bus.set_thread(t, round=1)
    bus.create_job(t, "review", {"mode": "first"}, None)
    assert given(bus, t) == {"focus", "tested", "first"}
    bus.post(t, "antigravity", f"see {at('own')} and {at('late')}", kind="message")
    refs = {**bus.thread(t)["refs"], "focus": f"{at('own')} {at('pushback')}", "last_focus": at("own"),
            "testing": f"{at('own')} {at('retested')}",
            "evidence": [{"title": "e", "text": at("first")},
                         {"title": "f", "text": f"{at('own')} {at('second')}", "round": 2, "head": "a" * 40}]}
    bus.set_thread(t, round=2, refs=json.dumps(refs))  # one head still: a pushback
    assert given(bus, t) == {"focus", "first", "pushback", "retested", "second"}
    # Evidence of an earlier follow-up came before what the reviewer said after it.
    bus.post(t, "system", "Review follow-up requested", kind="status")
    bus.post(t, "antigravity", f"{at('second')} says so", kind="message")
    bus.set_thread(t, round=3)
    assert "second" in given(bus, t) and "own" not in given(bus, t)
    # Only what a review's prompt shows: not another reviewer's debrief (codex-2 on PR #464).
    bus.post(t, "codex", f"by the way {at('debriefed')}", kind="debrief")
    bus.post(t, "codex", f"see {at('noted')}", kind="message")
    assert "noted" in given(bus, t) and "debriefed" not in given(bus, t)


def test_a_turn_without_pages_records_what_it_was_given(env, no_spawn, opens):
    """codex-1 on PR #464: a later turn that can open pages still has the addresses."""
    server(env)  # a build without open_page
    tid = discuss(env)
    assert DOC in " ".join(search.events(env, tid, "given")).split() and not search.events(env, tid, "page")


@pytest.mark.parametrize("reviewers", [{"reviewer": "antigravity"}, {"reviewer": None, "reviewers": ["antigravity", "codex"]}])
def test_an_address_stays_given_once_a_turn_had_it(env, no_spawn, reviewers):
    """antigravity-1 on PR #464: quoting an address from the request's focus, testing or evidence
    doesn't take it away on a later pass, nor does a later request that replaces the text."""
    bus = env["bus"]
    svc = Service(bus, "claude", bus.register_session("claude"))
    base, commit = search.git_repo(env["repo"])
    head = commit("two\n")
    many = " ".join(at(f"n{i}") for i in range(150))  # more than one event holds
    t = svc.request_review(repo=str(env["repo"]), base_commit_id=base, head_commit_id=head, focus=at("focus"), testing=f"{at('tested')} {many}",
                           evidence=[{"title": "e", "text": at("first")}], **reviewers)["thread"]["id"]

    def turn():
        w = Worker(bus, bus.jobs(t)[-1]["id"])
        w.given_upto["antigravity"] = 10**9
        w.note_given("antigravity")
        return set(w.given_addresses("antigravity"))
    asked = {at(x) for x in ("focus", "tested", "first")}
    assert asked <= turn()
    bus.post(t, "antigravity", f"{' '.join(asked)} {at('own')} {many}", kind="message")
    refs = {**bus.thread(t)["refs"], "testing": f"{at('tested')} {at('own')}",
            "evidence": [{"title": "e", "text": f"{at('first')} {at('own')}", "round": 2, "head": head}]}
    bus.set_thread(t, round=2, refs=json.dumps(refs))
    got = turn()
    assert asked | set(many.split()) <= got and at("own") not in got
    events = bus.events(t, agent="antigravity", kind="given")
    assert len(events) > 1 and turn() == got and len(bus.events(t, agent="antigravity", kind="given")) == len(events)
