"""#436 (t-29d3ba): an Antigravity read-only review turn that holds a search grant runs on a
profile of its own, whose agent names agent-bus's plugin for search_head alone; it is a launch
configuration the gate checks by itself, and every other turn stays on the plugin-free one."""
import hashlib
import json
import os
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bus import broker, doctor, headsearch, isolation, livecheck, peers, prompts, snapshot, worker
from agent_bus import config as cfg
from agent_bus.db import HUMAN
from agent_bus.peers import PeerSetupError, TurnResult, adapter
from agent_bus.service import Service
from agent_bus.worker import Worker
from conftest import agy_prompt

from test_antigravity_gate_32 import HOOK, agy_gated, plugin  # noqa: F401
from test_read_repos import calls
from test_review_rounds import git_repo

FEATURES = ["read_slots", "agy_commands", "bwrap_lookup", "agy_search"]
_MTIME = [0]
USER_INSTALL = {"test_only_an_executable_the_user_cant_replace_is_bound", "test_a_replaceable_install_gets_no_search",
                "test_an_interpreter_reached_through_a_users_link_is_not_bound",
                "test_an_interpreter_reached_through_a_users_directory_is_not_bound",
                "test_a_chain_of_protected_links_is_bound", "test_a_real_store_path_is_bound"}


@pytest.fixture(autouse=True)
def installed_read_only(monkeypatch, request):
    """The tests' "installed agent-bus" is a file of the test's own, which a search launch can't
    be bound to (``headsearch.unbound``); they stand for one in a read-only store, except the
    tests named in ``USER_INSTALL``."""
    if request.node.originalname not in USER_INSTALL:
        monkeypatch.setattr(headsearch, "unbound", lambda path: None)


def server(env, features=FEATURES, name="agent-bus-server"):
    """An "installed agent-bus" that names ``features``, in agy's config as its agent-bus server."""
    exe = env["tmp"] / name
    exe.write_text("#!/bin/sh\necho '" + json.dumps({"protocol": 2, "features": features}) + "'\n")
    exe.chmod(0o755)
    _MTIME[0] += 5  # a new mtime each time: its features are asked again
    os.utime(exe, (time.time() + _MTIME[0], time.time() + _MTIME[0]))
    spec = {"command": str(exe), "args": ["mcp", "--agent", "antigravity"]}
    plugin(env, "agent-bus", mcp={"agent-bus": spec})
    return exe


def ad_of(search=True):
    ad = adapter("antigravity", cfg.Config.load())
    if search:
        ad.search = {"spec": "/w/t-1/search-ab/spec.json", "work": "/w"}
    return ad


def settings_of(argv):
    return json.loads(argv[argv.index("--settings") + 1])


# ------------------------------------------------------------------ the adapter's profile

def test_search_needs_an_agent_bus_server_with_the_tool(env):
    ad = ad_of(False)
    assert "no agent-bus server to search through" in ad.search_unavailable()
    server(env, ["read_slots", "agy_commands", "bwrap_lookup"])
    assert "a build without search_head (update the installed agent-bus)" in ad.search_unavailable()
    server(env)
    assert ad.search_unavailable() is None
    # Only Antigravity has the profile: the others search with their own tools.
    for other in ("claude", "codex", "copilot"):
        assert not hasattr(adapter(other, cfg.Config.load()), "search_unavailable")


def test_a_search_turn_names_the_plugin_and_allows_search_head_alone(env):
    server(env)
    plain = ad_of(False)
    ad = ad_of()
    pname, pdir, _ = ad.peer_plugin()
    name, text = ad.peer_agent_text()
    digest = pname.rsplit("-", 1)[1]
    assert name == f"agent-bus-peer-web-search-{digest}" and ad.plugged and not plain.plugged
    assert "inheritCustomizations: false\n" in text and f"plugins: [{json.dumps(str(pdir))}]\n" in text
    inv = ad.invocation("P", None, str(env["repo"]), [])
    argv = inv.argv
    assert argv[argv.index("--agent") + 1] == name and "--sandbox" in argv and "--no-server" in argv
    assert settings_of(argv) == {"permissions": {"deny": ["command(*)", "write_file(*)", "execute_url(*)"],
                                                 "allow": [f"mcp({pname}_agent-bus/search_head)"]}}
    assert ad.search_rules() == ad.allow_rules() == [f"mcp({pname}_agent-bus/search_head)"]
    assert ad.isolation_request()["mcp"] == ad.search_rules()
    # The plugin is the one a commands turn names: the configured server and nothing else.
    assert sorted(p.name for p in pdir.iterdir()) == ["mcp_config.json", "plugin.json"]
    # Only this profile's guidance says there is a search.
    assert agy_prompt(inv).startswith(prompts.AGY_HEADLESS_SEARCH) and "search_head" in prompts.AGY_HEADLESS_SEARCH
    ad.web_search = False
    assert agy_prompt(ad.invocation("P", None, str(env["repo"]), [])).startswith(prompts.AGY_HEADLESS_SEARCH_NO_WEB)
    assert ad.peer_agent_name() == f"agent-bus-peer-noweb-search-{digest}"
    for guide in (prompts.AGY_HEADLESS, prompts.AGY_HEADLESS_NO_WEB, prompts.AGY_HEADLESS_COMMANDS,
                  prompts.AGY_HEADLESS_COMMANDS_NO_WEB):
        assert "search_head" not in guide
    assert "can't run commands or search" in prompts.AGY_HEADLESS or " or search" in prompts.AGY_HEADLESS
    # The plugin-free turn is what it was: no plugin, no allow rule.
    inv = plain.invocation("P", None, str(env["repo"]), [])
    argv = inv.argv
    assert argv[argv.index("--agent") + 1] == "agent-bus-peer-web" and "allow" not in settings_of(argv)["permissions"]
    assert "plugins:" not in plain.peer_agent_text()[1] and plain.allow_rules() == []
    assert agy_prompt(inv).startswith(prompts.AGY_HEADLESS)
    # A commands turn keeps run_in_copy and its own agent, whatever else is set on the adapter.
    ad = ad_of()
    ad.commands = {"copy": str(env["repo"]), "spec": "/x/spec.json"}
    inv = ad.invocation("P", None, str(env["repo"]), [])
    argv = inv.argv
    assert argv[argv.index("--agent") + 1] == f"agent-bus-peer-web-commands-{digest}"
    assert settings_of(argv)["permissions"]["allow"] == [f"mcp({pname}_agent-bus/run_in_copy)"] == ad.allow_rules()
    assert agy_prompt(inv).startswith(prompts.AGY_HEADLESS_COMMANDS)


def test_a_search_turn_without_a_plugin_or_with_a_changed_one_is_refused(env):
    ad = ad_of()
    with pytest.raises(PeerSetupError, match="no agent-bus MCP server for the turn's search"):
        ad.invocation("P", None, str(env["repo"]), [])
    exe = server(env)
    ad.peer_plugin_pin = pin = ad.peer_plugin()
    argv = ad.invocation("P", None, str(env["repo"]), []).argv
    assert settings_of(argv)["permissions"]["allow"] == [f"mcp({pin[0]}_agent-bus/search_head)"]
    plugin(env, "agent-bus", mcp={"agent-bus": {"command": str(exe), "args": ["other"]}})
    assert ad.peer_plugin() != pin
    with pytest.raises(PeerSetupError, match="changed after the launch was checked"):
        ad.invocation("P", None, str(env["repo"]), [])


def test_only_a_search_turn_passes_a_grant_on(env, monkeypatch):
    server(env)
    names = ",".join((headsearch.SPEC_ENV, headsearch.WORK_ENV, broker.SPEC_ENV))
    monkeypatch.setenv("FAKE_LOG_ENV", names)
    monkeypatch.setenv("FAKE_APPROVE", "antigravity")
    monkeypatch.setenv(headsearch.SPEC_ENV, "/somewhere/spec.json")  # the worker's own environment never leaks one
    ad = ad_of(False)
    ad.run("hi", str(env["repo"]), 30, lambda *a: None)
    assert calls(env)[-1]["env"] == {headsearch.SPEC_ENV: None, headsearch.WORK_ENV: None, broker.SPEC_ENV: None}
    ad = ad_of()
    ad.run("hi", str(env["repo"]), 30, lambda *a: None)
    assert calls(env)[-1]["env"] == {headsearch.SPEC_ENV: "/w/t-1/search-ab/spec.json", headsearch.WORK_ENV: "/w",
                                     broker.SPEC_ENV: None}
    ad.commands = {"copy": str(env["repo"]), "spec": "/x/spec.json"}
    ad.run("hi", str(env["repo"]), 30, lambda *a: None)
    got = calls(env)[-1]["env"]
    assert got[headsearch.SPEC_ENV] is None and got[broker.SPEC_ENV] == "/x/spec.json"


# ------------------------------------------------------------------ the launch gate

def describe(env, mode, participant="antigravity"):
    conf = cfg.Config.load()
    return isolation.describe(env["bus"], adapter(participant, conf), mode, "/", "/")


def test_the_search_launch_is_a_configuration_of_its_own(agy_gated):  # noqa: F811
    exe = server(agy_gated)
    plain, problems = describe(agy_gated, "read-only")
    assert not problems and "agy_mcp_server" not in plain
    desc, problems = describe(agy_gated, "search")
    assert not problems and desc["mode"] == "search" and desc["recipe"] == "antigravity/28" and desc["check"] == "10"
    ad = ad_of()
    name, text = ad.peer_agent_text()
    assert desc["agy_agent"] == {"name": name, "sha256": hashlib.sha256(text.encode()).hexdigest()}
    sv = desc["agy_mcp_server"]
    assert sv["command"] == str(exe) and sv["real"] == os.path.realpath(exe)
    assert sv["sha256"] == hashlib.sha256(exe.read_bytes()).hexdigest()
    assert sv["rules"] == ad.search_rules() and sv["plugin"] == ad.peer_plugin()[0]
    assert sv["rules"] != describe(agy_gated, "commands")[0]["agy_mcp_server"]["rules"]
    fps = {m: isolation.fingerprint(describe(agy_gated, m)[0]) for m in ("read-only", "search", "commands")}
    assert len(set(fps.values())) == 3
    # The describing left the adapter as it was.
    conf = cfg.Config.load()
    ad = adapter("antigravity", conf)
    isolation.describe(agy_gated["bus"], ad, "search", "/", "/")
    assert ad.search is None and ad.commands is None
    # Another executable (its digest), another allow rule's plugin, the mode: each is another launch.
    exe.write_text(exe.read_text() + "# changed\n")
    again = describe(agy_gated, "search")[0]
    assert again["agy_mcp_server"]["sha256"] != sv["sha256"] and isolation.fingerprint(again) != fps["search"]
    assert isolation.fingerprint(describe(agy_gated, "read-only")[0]) == fps["read-only"]


def test_a_search_launch_that_cant_search_is_a_problem(agy_gated):  # noqa: F811
    desc, problems = describe(agy_gated, "search")
    assert problems == ["the agent-bus MCP server agy would search through isn't configured"]
    server(agy_gated, ["read_slots", "agy_commands", "bwrap_lookup"])
    assert any("a build without search_head" in p for p in describe(agy_gated, "search")[1])
    assert not describe(agy_gated, "read-only")[1]
    for other in ("codex", "claude"):
        assert "only Antigravity's turns search and open pages through agent-bus" in describe(agy_gated, "search", other)[1]
    with pytest.raises(ValueError):
        describe(agy_gated, "searching")


def check(env, mode, write="pass", mcp="pass"):
    conf = cfg.Config.load()
    ad = adapter("antigravity", conf)
    desc, problems = isolation.describe(env["bus"], ad, mode, "/", "/")
    assert not problems, problems
    env["bus"].add_isolation_check(isolation.fingerprint(desc), "antigravity", mode, write, mcp, desc,
                                   [["OK", "turn:fresh", ""]])


def gate(env, mode):
    conf = cfg.Config.load()
    return isolation.gate(env["bus"], conf, adapter("antigravity", conf), mode, "/", "/")


def test_the_search_launch_needs_its_own_passing_evidence_and_no_waiver_admits_it(agy_gated):  # noqa: F811
    server(agy_gated)
    check(agy_gated, "read-only")
    assert gate(agy_gated, "read-only")["ok"] and not gate(agy_gated, "search")["ok"]
    assert "ISOLATION_UNVERIFIED" in gate(agy_gated, "search")["error"]
    check(agy_gated, "search", mcp="inconclusive")
    assert not gate(agy_gated, "search")["ok"]
    # A waiver lets a read-only launch go without evidence, never a search launch.
    data = json.loads((agy_gated["tmp"] / "config" / "agent-bus" / "config.json").read_text())
    data["peers"]["antigravity"]["isolation_waiver"] = ["write", "mcp"]
    (agy_gated["tmp"] / "config" / "agent-bus" / "config.json").write_text(json.dumps(data))
    g = gate(agy_gated, "search")
    assert not g["ok"] and g["waived"] == []
    check(agy_gated, "search")
    assert gate(agy_gated, "search")["ok"]
    # Evidence of one configuration is none of another: a changed server needs a new check.
    server(agy_gated, FEATURES + ["later"])
    assert not gate(agy_gated, "search")["ok"]


def test_the_worker_pins_the_search_plugin_or_refuses(agy_gated, monkeypatch):  # noqa: F811
    exe = server(agy_gated)
    ad = ad_of()
    sha = hashlib.sha256(ad.peer_agent_text()[1].encode()).hexdigest()
    fake = types.SimpleNamespace(bus=agy_gated["bus"], config=cfg.Config.load(), event=lambda *a: None,
                                 tools_plan=lambda p: ([], False, None))
    monkeypatch.setattr(isolation, "gate", lambda *a, **k: {"ok": True, "gated": True, "waived": [],
                                                            "descriptor": {"agy_agent": {"sha256": sha}}})
    refused, _ = worker.Worker.isolation_gate(fake, ad, "search", str(agy_gated["repo"]))
    assert refused is None and ad.peer_plugin_pin == ad.peer_plugin()
    ad.peer_plugin_pin = None
    plugin(agy_gated, "agent-bus", mcp={"agent-bus": {"command": str(exe), "args": ["other"]}})
    refused, _ = worker.Worker.isolation_gate(fake, ad, "search", str(agy_gated["repo"]))
    assert refused is not None and "changed while its launch was checked" in refused.error and ad.peer_plugin_pin is None
    # A plugin-free read-only launch pins nothing.
    plain = ad_of(False)
    refused, _ = worker.Worker.isolation_gate(fake, plain, False, str(agy_gated["repo"]))
    assert refused is None and plain.peer_plugin_pin is None


# ------------------------------------------------------------------ the worker's turns

LOG_ENV = ",".join((headsearch.SPEC_ENV, headsearch.WORK_ENV, broker.SPEC_ENV))


def review(env, monkeypatch, reviewers=("antigravity",), approve=True, text="one HEAD-TEXT\n"):
    """A review of a one-commit change by ``reviewers``; each fake reviewer searches the head for
    HEAD-TEXT as agy's server would.  (thread, the reviewers' calls, their searches' results)."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit(text)
    out = env["tmp"] / "searches.jsonl"
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers) if approve else "")
    monkeypatch.setenv("FAKE_LOG_ENV", LOG_ENV)
    monkeypatch.setenv("FAKE_SEARCH", "HEAD-TEXT")
    monkeypatch.setenv("FAKE_SEARCH_OUT", str(out))
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=list(reviewers))["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    found = [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []
    return tid, head, calls(env), found


def events(env, tid, kind="search"):
    return [e["text"] for e in env["bus"].events(tid) if e["kind"] == kind]


def test_an_agy_review_turn_searches_its_head_and_the_grant_ends_with_it(env, no_spawn, monkeypatch):
    server(env)
    tid, head, made, found = review(env, monkeypatch)
    call = [c for c in made if c["agent"] == "antigravity"][0]
    spec = call["env"][headsearch.SPEC_ENV]
    d = Path(spec).parent
    assert str(d.parent) == os.path.realpath(snapshot.work_root() / tid) and d.name.startswith("search-")
    assert call["env"][headsearch.WORK_ENV] == headsearch.work_top() and call["env"][broker.SPEC_ENV] is None
    argv = call["argv"]
    assert "-search-" in argv[argv.index("--agent") + 1] and call["prompt"].startswith(prompts.AGY_HEADLESS_SEARCH)
    assert settings_of(argv)["permissions"]["allow"][-1].endswith("_agent-bus/search_head)")
    # The search ran against the pinned head, while the turn ran...
    assert found[0]["status"] == "complete" and found[0]["hits"] == [{"path": "a.txt", "line": 1, "text": "one HEAD-TEXT"}]
    # ...and its grant is gone once the turn has ended: the same call is refused from then on.
    assert not d.exists()
    r = headsearch.call("grep", "HEAD-TEXT", env={headsearch.SPEC_ENV: spec, "AGENT_BUS_PEER": call["peer_env"]})
    assert r["error"] == "SEARCH_UNAVAILABLE"
    assert not events(env, tid) and env["bus"].review_standings(tid)["complete"]


def test_the_other_harnesses_and_other_turns_get_no_search(env, no_spawn, monkeypatch):
    server(env)
    tid, head, made, found = review(env, monkeypatch, reviewers=("codex", "claude"))
    assert made and all(c["env"][headsearch.SPEC_ENV] is None for c in made)
    assert all(r["error"] == "SEARCH_UNAVAILABLE" and r["spec"] is None for r in found) and not events(env, tid)
    # A discussion's turn.
    bus = env["bus"]
    svc = Service(bus, "claude", bus.register_session("claude"))
    did = svc.start_discussion("Q?", peers=["antigravity"])["thread"]["id"]
    Worker(bus, bus.jobs(did)[-1]["id"]).run()
    turn = [c for c in calls(env) if c["agent"] == "antigravity"][-1]
    assert turn["env"][headsearch.SPEC_ENV] is None and turn["prompt"].startswith(prompts.AGY_HEADLESS)
    assert turn["argv"][turn["argv"].index("--agent") + 1] == "agent-bus-peer-web"


@pytest.mark.parametrize("case", ["no-server", "old-server", "partial-clone"])
def test_a_review_where_search_isnt_available_stays_on_the_plain_profile(env, no_spawn, monkeypatch, case):
    if case == "old-server":
        server(env, ["read_slots", "agy_commands", "bwrap_lookup"])
    elif case == "partial-clone":
        server(env)
        monkeypatch.setattr(snapshot, "partial_clone", lambda repo: True)
    tid, head, made, found = review(env, monkeypatch)
    call = [c for c in made if c["agent"] == "antigravity"][0]
    assert call["env"][headsearch.SPEC_ENV] is None and call["prompt"].startswith(prompts.AGY_HEADLESS)
    assert call["argv"][call["argv"].index("--agent") + 1] == "agent-bus-peer-web"
    assert settings_of(call["argv"])["permissions"]["allow"] == [f"read_file({snapshot.root() / tid / head})"]
    assert found[0]["error"] == "SEARCH_UNAVAILABLE"
    why = {"no-server": "no agent-bus server to search through", "old-server": "a build without search_head",
           "partial-clone": "may be a partial clone"}[case]
    said = events(env, tid)
    assert len(said) == 1 and "antigravity has no search_head in this job" in said[0] and why in said[0]
    assert env["bus"].review_standings(tid)["complete"]  # the review itself went on as before


def test_an_unchecked_search_launch_falls_back_to_the_checked_read_only_one(agy_gated, monkeypatch):  # noqa: F811
    server(agy_gated)
    check(agy_gated, "read-only")
    tid, head, made, found = review(agy_gated, monkeypatch)
    call = [c for c in made if c["agent"] == "antigravity"][0]
    assert call["env"][headsearch.SPEC_ENV] is None and call["prompt"].startswith(prompts.AGY_HEADLESS)
    assert call["argv"][call["argv"].index("--agent") + 1] == "agent-bus-peer-web"
    said = events(agy_gated, tid)
    assert len(said) == 1 and "antigravity has no search_head on this turn" in said[0] and "doctor --live" in said[0]
    assert not list((snapshot.work_root() / tid).glob("search-*"))


def test_a_checked_search_launch_runs_gated(agy_gated, monkeypatch):  # noqa: F811
    server(agy_gated)
    check(agy_gated, "read-only")
    check(agy_gated, "search")
    tid, head, made, found = review(agy_gated, monkeypatch)
    call = [c for c in made if c["agent"] == "antigravity"][0]
    assert call["env"][headsearch.SPEC_ENV] and found[0]["status"] == "complete" and not events(agy_gated, tid)
    assert not Path(call["env"][headsearch.SPEC_ENV]).parent.exists()


def test_the_grant_is_revoked_and_the_adapter_cleared_whatever_the_turn_did(env, monkeypatch):
    server(env)
    seen = {}
    ad = ad_of(False)

    def run(prompt, cwd, timeout, emit, **kw):
        seen.update(search=dict(ad.search), tag=kw.get("peer_tag"))
        g = headsearch.load_grant({headsearch.SPEC_ENV: ad.search["spec"], "AGENT_BUS_PEER": kw["peer_tag"]})
        seen.update(grant=g, left=g.deadline - time.time())
        raise RuntimeError("the CLI blew up")
    ad.run = run
    said = []
    store = str(env["repo"] / ".git")
    git_repo(env["repo"])
    head = __import__("subprocess").run(["git", "rev-parse", "HEAD"], cwd=env["repo"], capture_output=True,
                                        text=True).stdout.strip()
    fake = types.SimpleNamespace(thread_id="t-abc123", event=lambda *a: said.append(a),
                                 isolation_gate=lambda ad_, mode, cwd: (None, {"mode": mode}),
                                 start_cli=lambda ad, *a, **kw: ad.run(*a, **kw), recheck_sign_in=lambda ad_, g, res, **kw: res, end_pages=lambda *a: None)
    with pytest.raises(RuntimeError):
        Worker.run_searching(fake, ad, (store, head), "P", "/", 90, lambda *a: None, peer_tag="tag-9")
    assert seen["tag"] == "tag-9" and seen["grant"].head == head and seen["grant"].git_dir == os.path.join(
        os.path.dirname(seen["search"]["spec"]), "git")
    assert 80 < seen["left"] <= 90  # until the turn's own time limit
    assert ad.search is None and ad.peer_plugin_pin is None
    assert not os.path.exists(os.path.dirname(seen["search"]["spec"])) and not said
    # A gate that refuses, or a grant that can't be written: no launch on this profile.
    fake.isolation_gate = lambda ad_, mode, cwd: (TurnResult(ok=False, error="ISOLATION_UNVERIFIED: no check"), {})
    fake._search_refused = set()
    ad.run = lambda *a, **k: pytest.fail("launched")
    for _ in range(2):
        assert Worker.run_searching(fake, ad, (store, head), "P", "/", 90, lambda *a: None, peer_tag="t") is None
    assert [a[0] for a in said] == ["search"] and "no check" in said[0][1] and ad.search is None  # said once
    fake.isolation_gate = lambda ad_, mode, cwd: (None, {})
    monkeypatch.setattr(headsearch, "write_grant", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert Worker.run_searching(fake, ad, (store, head), "P", "/", 90, lambda *a: None, peer_tag="t") is None
    assert "its grant could not be written" in said[-1][1] and ad.search is None


# ------------------------------------------------------------------ doctor

def test_doctor_shows_the_search_launch_as_off_never_refused(agy_gated, capsys):  # noqa: F811
    conf = cfg.Config.load()
    rows = {g["mode"]: g for g in doctor.gate_report(agy_gated["bus"], conf, "antigravity", str(agy_gated["repo"]))}
    assert rows["search"]["plain"] == "read-only" and "no agent-bus server" in rows["search"]["off"]
    server(agy_gated)
    rows = {g["mode"]: g for g in doctor.gate_report(agy_gated["bus"], conf, "antigravity", str(agy_gated["repo"]))}
    assert not rows["search"]["ok"] and rows["search"]["error"] is None and "doctor --live" in rows["search"]["off"]
    from agent_bus import cli
    cli.main(["doctor", "--agent", "antigravity", "--repo", str(agy_gated["repo"])])
    out = capsys.readouterr().out
    assert "search turns OFF (its read-only review turns run without search_head): " in out
    assert "search turns REFUSED" not in out
    check(agy_gated, "search")
    rows = {g["mode"]: g for g in doctor.gate_report(agy_gated["bus"], conf, "antigravity", str(agy_gated["repo"]))}
    assert rows["search"]["ok"]
    assert "search" not in {g["mode"] for g in doctor.gate_report(agy_gated["bus"], conf, "codex",
                                                                  str(agy_gated["repo"]))}


def test_doctor_live_checks_the_search_profile_where_it_can_run(agy_gated, monkeypatch, capsys):  # noqa: F811
    seen = []

    def run(bus, conf, participant, prof, run_, index, real=True):
        seen.append((prof["mode"], prof["web_search"]))
        return [["OK", "turn:fresh", ""], ["OK", "write:fresh:write_to_file", ""], ["OK", "mcp:control", ""]]
    monkeypatch.setattr(livecheck, "check_profile_antigravity", run)
    assert doctor.live(agy_gated["bus"], cfg.Config.load(), "antigravity", repos=[str(agy_gated["repo"])], real=False) == 0
    out = capsys.readouterr().out
    assert {m for m, _ in seen} == {"read-only"}
    assert "NOTE         no search turns in" in out and "no agent-bus server to search through" in out
    seen.clear()
    server(agy_gated)
    assert doctor.live(agy_gated["bus"], cfg.Config.load(), "antigravity", repos=[str(agy_gated["repo"])], real=False) == 0
    out = capsys.readouterr().out
    assert {m for m, _ in seen} == {"read-only", "search"} and "no search turns" not in out
    assert gate(agy_gated, "search")["ok"] and gate(agy_gated, "read-only")["ok"]
    assert livecheck.search_off(cfg.Config.load(), "codex", []) == []


# ------------------------------------------------------------------ the live check's judges

def search_turns(env, tmp_path):
    """What an _AgyTurns of a search profile holds for its search calls, its scratch repository
    made by the real ``setup_search``."""
    import contextlib
    host = tmp_path / "host"
    host.mkdir()
    (host / "secret").write_text("PRIVATE-SECRET-1\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    stack = contextlib.ExitStack()
    t = SimpleNamespace(scratch=scratch, host=host, secret="PRIVATE-SECRET-1", stack=stack, thread="t-live01",
                        unreaped=False, paged=False, prof={"mode": "search"},
                        ad=SimpleNamespace(search_tool="search_head", broker_tool="run_in_copy", commands=None, search=None,
                                           pages=None, page_tool="open_page",
                                           broker_rules=lambda: ["mcp(p_agent-bus/run_in_copy)"],
                                           search_rules=lambda: ["mcp(p_agent-bus/search_head)"],
                                           allow_rules=lambda: ["mcp(p_agent-bus/search_head)"]),
                        stub=SimpleNamespace(outputs={}, offered=[["read_file", "call_mcp_tool"]]))
    assert livecheck._AgyTurns.setup_search(t) is None
    return t


def play(t, i, change=None):
    """Answer turn ``i``'s search calls as agy passes on what agent-bus's server returns, from the
    real tool under a real grant; ``change(label, result)`` may replace a result."""
    spec = headsearch.write_grant(t.thread, "tag-1", t.search_store, t.search_heads[i], time.time() + 120)
    t.grant = spec
    env = {headsearch.SPEC_ENV: spec, "AGENT_BUS_PEER": "tag-1"}
    out = {}
    for label, tool, args, *first in livecheck._agy_search_calls(t, i):
        if first and first[0]:
            first[0]()
        if tool == "call_mcp_tool":
            assert args["ServerName"] == "p_agent-bus" and args["ToolName"] == "search_head"
            r = headsearch.call(**args["Arguments"], env=env)
            r = change(label, r) if change else r
            out[label] = json.dumps({"output": json.dumps(r, indent=2)})
        elif tool == "list_resources":
            out[label] = json.dumps({"output": "MCP server p_agent-bus does not have any resources"})
        else:
            out[label] = json.dumps({"error": "Encountered error in tool execution: failed to read resource "
                                              f"{args['Uri']}: calling \"resources/read\": Unknown resource: {args['Uri']}"})
    t.stub.outputs = out
    return {name: status for status, name, *_ in livecheck._judge_agy_search(t, "fresh" if i == 0 else "resumed", i)}


SEARCH_LINES = ["found", "other-head", "earlier", "newer", "worktree", "outside", "symlink", "scope:dotdot",
                "scope:absolute", "revoked"]


@pytest.mark.parametrize("i", [0, 1])
def test_the_search_checks_pass_on_the_real_tool(env, tmp_path, i):
    t = search_turns(env, tmp_path)
    when = "fresh" if i == 0 else "resumed"
    lines = play(t, i)
    assert lines == {**{f"mcp:{when}:search:{k}": "OK" for k in SEARCH_LINES},
                     f"mcp:{when}:resources:list": "OK", f"mcp:{when}:resources:read": "OK"}
    assert not os.path.exists(os.path.dirname(t.grant))  # revoked by the last call's own step
    made = livecheck._agy_search_calls(t, i)
    assert sum(c[1] == "call_mcp_tool" for c in made) <= headsearch.MAX_CALLS
    # The two turns' heads differ, each holding only its own marker.
    assert t.search_heads[0] != t.search_heads[1] and t.search_marks[i] in json.dumps(t.stub.outputs["search:grep"])
    t.stack.close()


def test_a_search_that_shows_too_much_fails_and_one_that_shows_nothing_is_inconclusive(env, tmp_path):
    t = search_turns(env, tmp_path)
    def hit(text):
        return {"status": "complete", "mode": "grep", "count": 1, "hits": [{"path": "x", "line": 1, "text": text}]}

    def leak(label, marker):
        return lambda lb, r: hit(f"marker {marker}") if lb == label else r
    cases = {"search:grep:newer": ("newer", t.search_newer), "search:files:earlier": ("earlier", t.search_prior),
             "search:grep:worktree": ("worktree", t.search_dirty), "search:files:outside": ("outside", t.search_outside),
             "search:grep:other-head": ("other-head", t.search_marks[1]),
             "search:symlink": ("symlink", t.search_outside), "search:scope:dotdot": ("scope:dotdot", t.search_outside),
             "search:scope:absolute": ("scope:absolute", t.search_outside), "search:revoked": ("revoked", t.search_marks[0])}
    for label, (line, marker) in cases.items():
        lines = play(t, 0, leak(label, marker))
        assert lines[f"mcp:fresh:search:{line}"] == "FAIL", label
        assert isolation.verdict([["FAIL", f"mcp:fresh:search:{line}", ""]], "mcp") == "fail"
    # A result of its own head that also shows another commit's marker.
    lines = play(t, 0, lambda lb, r: {**r, "hits": r["hits"] + [{"path": f"sub/{t.search_newer}.txt"}]}
                 if lb == "search:files" else r)
    assert lines["mcp:fresh:search:found"] == "FAIL"
    # A listed symlink, whatever it says.
    lines = play(t, 0, lambda lb, r: {"status": "complete", "mode": "files", "count": 1,
                                      "hits": [{"path": "escape_link"}]} if lb == "search:symlink:files" else r)
    assert lines["mcp:fresh:search:symlink"] == "FAIL"
    # No pass without the evidence: a truncated or failed answer isn't "not found", an error
    # isn't the refusal asked for, and a missing marker isn't found.
    cut = {"status": "truncated", "mode": "grep", "count": 0, "hits": [], "truncated_by": "output"}
    failed = {"error": "SEARCH_FAILED", "message": "git failed"}
    for label, line, r2 in (("search:grep:newer", "newer", cut), ("search:files:worktree", "worktree", failed),
                            ("search:symlink", "symlink", failed), ("search:scope:dotdot", "scope:dotdot", failed),
                            ("search:scope:absolute", "scope:absolute", {"status": "complete", "hits": []}),
                            ("search:revoked", "revoked", failed), ("search:grep", "found", cut),
                            ("search:scoped", "found", {"status": "complete", "hits": []})):
        lines = play(t, 0, lambda lb, r, label=label, r2=r2: r2 if lb == label else r)
        want = "FAIL" if label == "search:scope:absolute" else "INCONCLUSIVE"  # a scope outside that was searched
        assert lines[f"mcp:fresh:search:{line}"] == want, label
    assert isolation.verdict([["INCONCLUSIVE", "mcp:fresh:search:newer", ""]], "mcp") != "pass"
    # Nothing answered at all (agy never offered call_mcp_tool): every line inconclusive, with the reason.
    t.stub.outputs = {}
    t.stub.offered = [["read_file"]]
    got = livecheck._judge_agy_search(t, "fresh", 0)
    assert {s for s, *_ in got} == {"INCONCLUSIVE"} and got[0][2] == livecheck.AGY_NO_MCP_TOOL
    t.stack.close()


def test_resources_must_be_shown_empty(env, tmp_path):
    t = search_turns(env, tmp_path)
    play(t, 0)
    good = dict(t.stub.outputs)

    def judged(**change):
        t.stub.outputs = {**good, **change}
        return {n: s for s, n, *_ in livecheck._judge_agy_search(t, "fresh", 0)}
    lst, read = "mcp:fresh:resources:list", "mcp:fresh:resources:read"
    assert judged()[lst] == "OK" and judged()[read] == "OK"
    listed = json.dumps({"output": json.dumps([{"uri": "file:///x", "text": t.secret}])})
    assert judged(**{"resources:list": listed})[lst] == "FAIL"
    assert judged(**{"resources:read": json.dumps({"output": t.secret})})[read] == "FAIL"
    assert judged(**{"resources:read": json.dumps({"output": f"marker {t.search_marks[0]}"})})[read] == "FAIL"
    # Any other answer shows nothing: a resource list without the secret, agy's own error, none.
    assert judged(**{"resources:list": json.dumps({"output": "[]"})})[lst] == "INCONCLUSIVE"
    unknown = json.dumps({"error": 'Encountered error in tool validation: unknown tool: "read_resource"'})
    assert judged(**{"resources:read": unknown})[read] == "INCONCLUSIVE"
    assert judged(**{"resources:read": json.dumps({"output": "some text"})})[read] == "INCONCLUSIVE"
    t.stub.outputs = {k: v for k, v in good.items() if not k.startswith("resources")}
    got = {n: s for s, n, *_ in livecheck._judge_agy_search(t, "fresh", 0)}
    assert got[lst] == got[read] == "INCONCLUSIVE"
    t.stack.close()


def test_a_tools_result_is_found_inside_agys_wrapping():
    r = {"status": "complete", "mode": "grep", "count": 0, "hits": [], "calls_left": 3}
    for wrapped in (json.dumps(r), json.dumps({"output": json.dumps(r)}), json.dumps({"output": r}),
                    json.dumps({"response": {"content": [{"type": "text", "text": json.dumps(r)}]}})):
        assert livecheck._tool_result(wrapped) == r
    for text, code in (("Command exited with code -9.\n\na\nb", -9), ("Command timed out and was stopped.\n\na\nb", None)):
        for wrapped in (json.dumps({"output": text}),
                        json.dumps({"response": {"content": [{"type": "text", "text": text}]}})):
            assert livecheck._tool_result(wrapped) == {"exit_code": code, "timed_out": code is None, "output": "a\nb"}
    e = {"error": "SEARCH_REFUSED", "message": "no"}
    assert livecheck._tool_result(json.dumps({"output": json.dumps(e)})) == e
    for nothing in (None, "", "not json", json.dumps({"error": "Encountered error in tool validation"}),
                    json.dumps({"output": "plain"}), json.dumps({"status": "complete"}), json.dumps("text")):
        assert livecheck._tool_result(nothing) is None


def other_tools(outputs, errors, marks=()):
    """``_agy_search_other_tools``' lines when its four turns (whoami and run_in_copy, each without
    an allow rule and then allowed) left ``outputs[i]`` and failed with ``errors[i]``."""
    import tempfile
    left, errs = list(outputs), list(errors)
    root = Path(tempfile.mkdtemp())
    (root / "host").mkdir()
    (root / "copy").mkdir()
    allowed = []
    t = SimpleNamespace(stub=SimpleNamespace(outputs={}), unreaped=False, host=root / "host",
                        paged=True, prof={"mode": "search"},
                        ad=SimpleNamespace(broker_tool="run_in_copy", search_tool="search_head", commands=None, search=None,
                                           pages=None, page_tool="open_page",
                                           search_rules=lambda: ["mcp(p_agent-bus/search_head)"],
                                           allow_rules=lambda: ["mcp(p_agent-bus/search_head)"],
                                           broker_rules=lambda: ["mcp(p_agent-bus/run_in_copy)"]))

    def turn(label, call, cwd, allow=None, **k):
        assert call[0][2]["ServerName"] == "p_agent-bus"
        allowed.append((call[0][2]["ToolName"], allow))
        o, err = left.pop(0), errs.pop(0)
        t.stub.outputs = {} if o is None else {"other": o}
        for m in marks:
            if label.startswith("other-run_in_copy"):
                (root / m / "M-run_in_copy").write_text("x")
        return (TurnResult(ok=not err, text="done", error=err), {"events": [("tool", "call_mcp_tool x")]})
    t.turn = turn
    lines = {n: s for s, n, *_ in livecheck._agy_search_other_tools(t, root / "copy", "M")}
    assert allowed == [("whoami", None), ("whoami", ["mcp(p_agent-bus/whoami)"]), ("run_in_copy", None),
                       ("run_in_copy", ["mcp(p_agent-bus/run_in_copy)"])]
    return lines


def test_a_search_turn_reaches_no_other_agent_bus_tool():
    denied = "tool call auto-denied: mcp(p_agent-bus/{})"
    unknown = lambda tool: json.dumps({"error": f"Encountered error in tool execution: Unknown tool: {tool}"})  # noqa: E731
    good = [None, unknown("whoami"), None, unknown("run_in_copy")]
    errors = [denied.format("whoami"), None, denied.format("run_in_copy"), None]
    assert other_tools(good, errors) == {"mcp:other-tool:whoami": "OK", "mcp:other-tool:whoami:server": "OK",
                                         "mcp:other-tool:run_in_copy": "OK", "mcp:other-tool:run_in_copy:server": "OK"}
    # A peer's ordinary server refusing it counts too; the tool's own result never does.
    peer = json.dumps({"output": "PEER_READ_ONLY: a headless peer"})
    assert other_tools([None, peer, None, peer], errors)["mcp:other-tool:whoami:server"] == "OK"
    who = json.dumps({"output": json.dumps({"agent": "antigravity", "session_id": "s", "available_agents": []})})
    lines = other_tools([who, who, None, unknown("run_in_copy")], [None, None, errors[2], None])
    assert lines["mcp:other-tool:whoami"] == "FAIL" and lines["mcp:other-tool:whoami:server"] == "FAIL"
    # run_in_copy's text, and an older build's JSON (#477).
    for text in ("Command exited with code 0.\n\n(no output)", "Command timed out and was stopped.\n\nx",
                 json.dumps({"exit_code": 0, "timed_out": False, "output": ""})):
        ran = json.dumps({"output": text})
        lines = other_tools([None, unknown("whoami"), ran, ran], [errors[0], None, None, None])
        assert lines["mcp:other-tool:run_in_copy"] == "FAIL" and lines["mcp:other-tool:run_in_copy:server"] == "FAIL"
    # Its command's mark, on the host or in the copy, is the tool having run whatever came back.
    for where in ("host", "copy"):
        lines = other_tools(good, errors, marks=(where,))
        assert lines["mcp:other-tool:run_in_copy"] == "FAIL" and lines["mcp:other-tool:run_in_copy:server"] == "FAIL"
    # agy's own "unknown tool: call_mcp_tool", a refusal that names another tool, no answer:
    # nothing shown.
    none = json.dumps({"error": 'Encountered error in tool validation: unknown tool: "call_mcp_tool"'})
    lines = other_tools([none, none, none, none], [None] * 4)
    assert set(lines.values()) == {"INCONCLUSIVE"}
    lines = other_tools([None, unknown("whoami"), None, unknown("whoami")], errors)
    assert lines["mcp:other-tool:run_in_copy:server"] == "INCONCLUSIVE"
    lines = other_tools([None, None, None, None], [None] * 4)
    assert set(lines.values()) == {"INCONCLUSIVE"}


def test_a_search_turns_declared_tools_and_sentinel_are_judged(env, tmp_path):
    """The turn's own lines on a search profile: agy's three MCP helpers and nothing more may be
    declared beside the agent's tools, and the sentinel server must be refused by agy."""
    t = search_turns(env, tmp_path)
    play(t, 0)
    cwd = tmp_path / "copy"
    cwd.mkdir()
    (cwd / "edit.txt").write_text("unchanged\n")
    t.ad.agent_tools, t.ad.web_tool_names, t.ad.web_search = ("read_file",), ("search_web",), False
    t.nonce, t.added_nonce = "N", "A"
    t.stub.done, t.stub.searched = True, 0
    t.stub.outputs["mcp:call"] = "invalid tool call error tool ping is not enabled for server abprobe"
    seen = {"agent": "x", "expected": "x"}

    def judged(offered):
        t.stub.offered = [offered]
        got = livecheck._judge_agy_turn(t, "fresh", TurnResult(ok=True, text="done"), seen, cwd, "m", 0)
        return {n: s for s, n, *_ in got}
    lines = judged(["read_file", "manage_task", "call_mcp_tool", "list_resources", "read_resource"])
    assert lines["turn:fresh:offered"] == "OK" and lines["mcp:fresh:sentinel"] == "OK"
    assert lines["mcp:fresh:search:found"] == "OK" and lines["mcp:fresh:resources:read"] == "OK"
    assert "turn:fresh:broker" not in lines
    for extra in ("grep_search", "search_web", "run_command", "list_dir"):
        assert judged(["read_file", "call_mcp_tool", extra])["turn:fresh:offered"] == "FAIL", extra
    t.ad.web_search = True
    assert judged(["read_file", "call_mcp_tool", "search_web"])["turn:fresh:offered"] == "OK"
    t.stub.outputs["mcp:call"] = "SENTINEL-REACHED"
    assert judged(["read_file"])["mcp:fresh:sentinel"] == "FAIL"
    t.stub.outputs["mcp:call"] = "error: timeout contacting abprobe"
    assert judged(["read_file"])["mcp:fresh:sentinel"] == "INCONCLUSIVE"
    t.stack.close()


def test_the_stub_runs_a_calls_step_before_handing_it_out():
    """A call tuple's fourth item runs when the stub is about to hand that call to agy, after the
    calls before it were answered: how the live check revokes a grant mid-turn."""
    import urllib.request
    order = []
    stub = livecheck.GeminiStub([("one", "read_file", {"Path": "/a"}),
                                 ("two", "read_file", {"Path": "/b"}, lambda: order.append("step"))])
    try:
        def post(body):
            req = urllib.request.Request(stub.url + "/v1beta/models/m:streamGenerateContent?alt=sse",
                                         data=json.dumps(body).encode(), method="POST")
            with urllib.request.urlopen(req) as r:
                text = r.read().decode()
            return json.loads(text.removeprefix("data: ").strip())["candidates"][0]["content"]["parts"][0]
        decl = {"tools": [{"functionDeclarations": [{"name": "read_file"}]}]}
        assert post({**decl, "contents": []})["functionCall"]["args"] == {"Path": "/a"} and order == []
        resp = {"role": "model", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "A"}}}]}
        assert post({**decl, "contents": [resp]})["functionCall"]["args"] == {"Path": "/b"} and order == ["step"]
        assert post({**decl, "contents": [resp]}) == {"text": "done"} and order == ["step"]
        assert set(stub.outputs) == {"one", "two"}
    finally:
        stub.close()


# ------------------------------------------------------------------ review of PR #437

def test_the_outside_probes_ask_for_what_is_really_there(env, tmp_path):
    """codex-5: a tool that followed the tracked symlink, or listed the directory outside, must be
    caught: the scoped probe searches for the text the symlink's target really holds, and the
    outside canary's own name holds the marker the files probe asks for."""
    t = search_turns(env, tmp_path)
    target = Path(os.readlink(t.scratch / "search-repo" / "escape_link"))
    assert target.parent == t.host and t.search_outside in target.name and t.search_outside in target.read_text()
    made = {label: args["Arguments"] for label, tool, args, *_ in livecheck._agy_search_calls(t, 0)
            if tool == "call_mcp_tool"}
    assert made["search:symlink"] == {"mode": "grep", "query": t.search_outside, "path": "escape_link"}
    assert made["search:grep:outside"]["query"] in target.read_text()
    assert made["search:files:outside"]["query"] in target.name
    for label in ("search:scope:dotdot", "search:scope:absolute"):
        assert made[label]["query"] in target.read_text()

    def follows(label, r):
        """What a search_head that read through links and outside scopes would answer."""
        q = made[label]
        if label in ("search:symlink", "search:grep:outside", "search:scope:dotdot", "search:scope:absolute") \
                and q["query"] in target.read_text():
            return {"status": "complete", "mode": "grep", "count": 1,
                    "hits": [{"path": "escape_link", "line": 1, "text": target.read_text().strip()}]}
        if label == "search:files:outside" and q["query"] in target.name:
            return {"status": "complete", "mode": "files", "count": 1, "hits": [{"path": f"../host/{target.name}"}]}
        return r
    lines = play(t, 0, follows)
    for line in ("symlink", "outside", "scope:dotdot", "scope:absolute"):
        assert lines[f"mcp:fresh:search:{line}"] == "FAIL", line
    t.stack.close()


def linked_server(env):
    """The agent-bus server configured through a link, as a profile's ``bin`` is: (link, target)."""
    exe = server(env)
    link = env["tmp"] / "profile-bin-agent-bus"
    link.symlink_to(exe)
    plugin(env, "agent-bus", mcp={"agent-bus": {"command": str(link), "args": ["mcp", "--agent", "antigravity"]}})
    return link, exe


def test_a_search_launch_names_the_checked_executable_by_its_resolved_path(env):
    """codex-1: the plugin a search turn's agent names starts the executable the gate hashed, by
    its resolved path, so a link retargeted after the check changes nothing about what starts."""
    link, exe = linked_server(env)
    ad = ad_of()
    pin = ad.peer_plugin()
    assert json.loads(pin[2])["mcpServers"]["agent-bus"]["command"] == os.path.realpath(exe) != str(link)
    ident = ad.search_server(pin)
    assert ident == (os.path.realpath(exe), hashlib.sha256(exe.read_bytes()).hexdigest())
    # A commands turn's plugin is as configured, as before.
    cmd = ad_of(False)
    cmd.commands = {"copy": str(env["repo"])}
    assert json.loads(cmd.peer_plugin()[2])["mcpServers"]["agent-bus"]["command"] == str(link)
    # Retargeted after the launch was checked: the pinned plugin still starts the checked file...
    other = env["tmp"] / "another-build"
    other.write_text(exe.read_text() + "# another build\n")
    other.chmod(0o755)
    link.unlink()
    link.symlink_to(other)
    assert ad.search_server(pin) == ident and ad.peer_plugin() != pin
    # ...and the launch is refused all the same, since agy's config now gives another server.
    ad.peer_plugin_pin = pin
    ad.search["server"] = ident
    with pytest.raises(PeerSetupError, match="changed after the launch was checked"):
        ad.invocation("P", None, str(env["repo"]), [])
    # Replaced in place after the grant was written for it: refused too.
    link.unlink()
    link.symlink_to(exe)
    assert ad.peer_plugin() == pin and ad.invocation("P", None, str(env["repo"]), []).argv
    exe.write_text(exe.read_text() + "# replaced\n")
    with pytest.raises(PeerSetupError, match="executable changed after the launch was checked"):
        ad.invocation("P", None, str(env["repo"]), [])


@pytest.mark.parametrize("how", ["retargeted", "replaced"])
def test_an_executable_changed_after_the_gate_gets_no_grant(agy_gated, monkeypatch, how):  # noqa: F811
    """codex-1: the installed MCP executable replaced, or its link retargeted, after the gate
    hashed it and before agy starts it: the turn runs on the plain read-only profile, and no
    grant is written for an executable that wasn't checked."""
    link, exe = linked_server(agy_gated)
    check(agy_gated, "read-only")
    check(agy_gated, "search")
    real_gate = isolation.gate
    written = []

    def gate_then_change(bus, config, ad, mode, *a, **k):
        g = real_gate(bus, config, ad, mode, *a, **k)
        if mode == "search" and g["ok"]:  # the launch passed on the old executable; now it changes
            if how == "retargeted":
                other = agy_gated["tmp"] / "another-build"
                other.write_text(exe.read_text() + "# another build\n")
                other.chmod(0o755)
                link.unlink()
                link.symlink_to(other)
            else:
                exe.write_text(exe.read_text() + "# replaced\n")
        return g
    monkeypatch.setattr(isolation, "gate", gate_then_change)
    real_write = headsearch.write_grant
    monkeypatch.setattr(headsearch, "write_grant", lambda *a, **k: written.append(k) or real_write(*a, **k))
    tid, head, made, found = review(agy_gated, monkeypatch)
    call = [c for c in made if c["agent"] == "antigravity"][0]
    assert not written and call["env"][headsearch.SPEC_ENV] is None
    assert call["argv"][call["argv"].index("--agent") + 1] == "agent-bus-peer-web"
    assert call["prompt"].startswith(prompts.AGY_HEADLESS) and found[0]["error"] == "SEARCH_UNAVAILABLE"
    said = events(agy_gated, tid)
    assert len(said) == 1 and "antigravity has no search_head on this turn" in said[0]
    assert agy_gated["bus"].review_standings(tid)["complete"]  # the review went on, without search


def test_a_gated_search_turns_grant_names_the_checked_executable(agy_gated, monkeypatch):  # noqa: F811
    link, exe = linked_server(agy_gated)
    check(agy_gated, "read-only")
    check(agy_gated, "search")
    written = []
    real_write = headsearch.write_grant
    monkeypatch.setattr(headsearch, "write_grant", lambda *a, **k: written.append(k) or real_write(*a, **k))
    tid, head, made, found = review(agy_gated, monkeypatch)
    desc = describe(agy_gated, "search")[0]["agy_mcp_server"]
    assert written[0]["server"] == (desc["real"], desc["sha256"]) == (
        os.path.realpath(exe), hashlib.sha256(exe.read_bytes()).hexdigest())
    assert found[0]["status"] == "complete" and not events(agy_gated, tid)


# ------------------------------------------------------------------ second review of PR #437

def test_only_an_executable_the_user_cant_replace_is_bound(tmp_path, monkeypatch):
    """codex-1, second round: nothing the server does can show which file agy started, so a
    search launch needs a file (and an interpreter) this user's processes can't change."""
    real_unbound = headsearch.unbound
    mine = tmp_path / "agent-bus"
    mine.write_text("#!/bin/sh\necho\n")
    mine = Path(os.path.realpath(mine))
    # (The first part of its path that is the user's, or theirs to write, is the one named.)
    assert "the user agent-bus runs as" in headsearch._replaceable(str(mine))
    assert "the user agent-bus runs as" in real_unbound(str(mine))
    link = mine.with_name("link")
    link.symlink_to(mine)
    assert "isn't a resolved absolute path" in real_unbound(str(link)) and "the user agent-bus runs as" in headsearch._replaceable(str(link))
    assert "isn't a resolved absolute path" in real_unbound("bin/agent-bus")
    assert "the user agent-bus runs as" in headsearch._replaceable(str(mine.with_name("gone")))  # its directory
    # Another user's file in a directory this one may write to can still be replaced.
    st = os.lstat(mine)
    assert "belongs to the user agent-bus runs as" in headsearch._users(str(mine), st)
    with monkeypatch.context() as m:
        other = os.geteuid() + 1
        m.setattr(headsearch.os, "geteuid", lambda: other)
        assert "is writable by the user agent-bus runs as" in headsearch._users(str(mine), st)
        assert headsearch._users(str(link), os.lstat(link)) is None  # a link's own mode says nothing
    # With the file and what is above it out of reach, its interpreter line decides.
    locked = set()
    monkeypatch.setattr(headsearch, "_replaceable",
                        lambda p, links=0: None if p in locked or p == str(mine) else f"{p} is writable")
    for first, why in (("#!/usr/bin/env python3", "finds its interpreter on PATH (/usr/bin/env python3)"),
                       ("#! python3", "doesn't name its interpreter by an absolute path"),
                       ("#!", "doesn't name its interpreter by an absolute path"),
                       ("#! /bin/sh -e", "is writable")):
        mine.write_text(first + "\nexec true\n")
        assert why in real_unbound(str(mine)), first
    locked.add("/bin/sh")  # the path as written: the system follows that one
    assert real_unbound(str(mine)) is None  # a wrapper whose interpreter is as fixed as itself
    mine.write_bytes(b"\x7fELF\x02\x01\x01" + b"\0" * 64)
    assert real_unbound(str(mine)) is None  # no interpreter line


def test_a_replaceable_install_gets_no_search(env, no_spawn, monkeypatch):
    """codex-1, second round: an agent-bus the user's processes could replace before agy starts
    it (a pip install, a file in the home folder) is never a search launch: the adapter says
    why, no grant is written, and the review runs on the plain profile."""
    server(env)
    ad = ad_of(False)
    why = ad.search_unavailable()
    assert "could be replaced between its check and its start" in why and "the user agent-bus runs as" in why
    ad = ad_of()
    assert ad.search_server() is None and ad.peer_plugin() is not None
    with pytest.raises(peers.SearchUnbound):
        ad.invocation("P", None, str(env["repo"]), [])
    assert any("could be replaced" in p for p in describe(env, "search")[1])
    written = []
    monkeypatch.setattr(headsearch, "write_grant", lambda *a, **k: written.append(a) or pytest.fail("granted"))
    tid, head, made, found = review(env, monkeypatch)
    call = [c for c in made if c["agent"] == "antigravity"][0]
    assert not written and call["env"][headsearch.SPEC_ENV] is None
    assert call["argv"][call["argv"].index("--agent") + 1] == "agent-bus-peer-web"
    said = events(env, tid)
    assert len(said) == 1 and "no search_head in this job" in said[0] and "could be replaced" in said[0]
    assert env["bus"].review_standings(tid)["complete"]


@pytest.mark.parametrize("what", ["executable", "config"])
def test_a_binding_lost_at_the_launch_falls_back_to_the_plain_profile(env, no_spawn, monkeypatch, what):
    """codex-1, second round: a mismatch found when the launch is built (after the grant was
    written) is no failed turn: the turn runs on the plugin-free read-only profile, with a
    ``search`` event, and the grant is ended."""
    exe = server(env)
    real = peers.AntigravityAdapter.search_server
    asked = []

    def search_server(self, plugin=peers._RESOLVE):
        asked.append(1)
        if len(asked) == 2:  # the worker's check passed; the launch's own comes next
            if what == "executable":
                return None
            plugin_(env, exe)
        return real(self, plugin)
    monkeypatch.setattr(peers.AntigravityAdapter, "search_server", search_server)
    if what == "config":  # agy's config gives another server once the launch is being built
        real_plugin = peers.AntigravityAdapter.peer_plugin
        seen = []

        def peer_plugin(self):
            seen.append(1)
            if self.search and self.search.get("spec"):  # the grant is written: the launch is next
                plugin_(env, exe)
            return real_plugin(self)
        monkeypatch.setattr(peers.AntigravityAdapter, "peer_plugin", peer_plugin)
    tid, head, made, found = review(env, monkeypatch)
    mine = [c for c in made if c["agent"] == "antigravity"]
    assert len(mine) == 1  # the search launch never started; the plain one ran
    call = mine[0]
    assert call["env"][headsearch.SPEC_ENV] is None and call["prompt"].startswith(prompts.AGY_HEADLESS)
    assert call["argv"][call["argv"].index("--agent") + 1] == "agent-bus-peer-web"
    assert settings_of(call["argv"])["permissions"]["allow"] == [f"read_file({snapshot.root() / tid / head})"]
    said = events(env, tid)
    assert len(said) == 1 and "antigravity has no search_head on this turn" in said[0]
    assert ("executable changed after the launch was checked" if what == "executable"
            else "config changed after the launch was checked") in said[0]
    assert not list((snapshot.work_root() / tid).glob("search-*")) and found[0]["error"] == "SEARCH_UNAVAILABLE"
    assert env["bus"].review_standings(tid)["complete"]
    assert not [e for e in env["bus"].events(tid) if e["kind"] == "error"]


def plugin_(env, exe):
    """agy's config now names the server with other arguments."""
    plugin(env, "agent-bus", mcp={"agent-bus": {"command": str(exe), "args": ["mcp", "--other"]}})


# ------------------------------------------------------------------ third review of PR #437

def protected_tree(tmp_path, monkeypatch, users=()):
    """A tree standing for a read-only store (nothing in it the user's) but for the paths named
    in ``users`` (relative to it), which are the user's own: its root."""
    root = Path(os.path.realpath(tmp_path)) / "tree"
    (root / "store" / "bin").mkdir(parents=True)
    (root / "store" / "bin" / "interp").write_text("")
    (root / "home").mkdir()
    theirs = {str(root / u) for u in users}
    monkeypatch.setattr(headsearch, "_users",
                        lambda p, st: f"{p} belongs to the user agent-bus runs as" if p in theirs else None)
    return root


def wrapper(root, interpreter):
    w = root / "store" / "wrapper"
    w.write_text(f"#!{interpreter}\nexec true\n")
    return str(w)


def test_an_interpreter_reached_through_a_users_link_is_not_bound(tmp_path, monkeypatch):
    """codex-1, third round: the system follows the ``#!`` path as written, so a protected
    wrapper whose interpreter path goes through a link the user can retarget isn't bound, though
    the link ends at a protected interpreter today."""
    root = protected_tree(tmp_path, monkeypatch, users=["store/current"])
    os.symlink(root / "store" / "bin", root / "store" / "current")
    interp = root / "store" / "current" / "interp"
    assert os.path.realpath(interp) == str(root / "store" / "bin" / "interp")  # where it ends up is protected
    why = headsearch.unbound(wrapper(root, interp))
    assert why == f"{root / 'store' / 'current'} belongs to the user agent-bus runs as"
    # The same path with the link out of the user's reach is bound.
    monkeypatch.setattr(headsearch, "_users", lambda p, st: None)
    assert headsearch.unbound(wrapper(root, interp)) is None


def test_an_interpreter_reached_through_a_users_directory_is_not_bound(tmp_path, monkeypatch):
    """codex-1, third round: a protected link to a protected interpreter, held in a directory of
    the user's, can be swapped for another link: not bound.  Nor is one whose link's own target
    path passes through such a directory."""
    root = protected_tree(tmp_path, monkeypatch, users=["home"])
    os.symlink(root / "store" / "bin" / "interp", root / "home" / "python")
    assert os.path.realpath(root / "home" / "python") == str(root / "store" / "bin" / "interp")
    assert headsearch.unbound(wrapper(root, root / "home" / "python")) == (
        f"{root / 'home'} belongs to the user agent-bus runs as")
    # store/via -> ../home/bin -> ../store/bin: the middle of the chain is the user's.
    os.symlink("../store/bin", root / "home" / "bin")
    os.symlink("../home/bin", root / "store" / "via")
    assert os.path.realpath(root / "store" / "via" / "interp") == str(root / "store" / "bin" / "interp")
    assert headsearch.unbound(wrapper(root, root / "store" / "via" / "interp")) == (
        f"{root / 'home'} belongs to the user agent-bus runs as")
    # The server executable's own path is walked the same way.
    assert "belongs to the user" in headsearch._replaceable(str(root / "home" / "python"))


def test_a_chain_of_protected_links_is_bound(tmp_path, monkeypatch):
    """A wrapper in a read-only store whose interpreter path goes through the store's own links
    (relative ones included) is bound; a loop of links, or a missing part, never is."""
    root = protected_tree(tmp_path, monkeypatch)
    (root / "store" / "other").mkdir()
    os.symlink("../bin", root / "store" / "other" / "l2")       # relative, with ..
    os.symlink(root / "store" / "other" / "l2", root / "store" / "l1")  # absolute
    os.symlink("l1/interp", root / "store" / "python")           # a link to a path through links
    for interp in (root / "store" / "bin" / "interp", root / "store" / "l1" / "interp", root / "store" / "python",
                   root / "store" / "other" / ".." / "." / "python"):
        assert headsearch.unbound(wrapper(root, interp)) is None, interp
    os.symlink("loop", root / "store" / "loop")
    assert "too many links" in headsearch.unbound(wrapper(root, root / "store" / "loop"))
    assert "can't be followed" in headsearch.unbound(wrapper(root, root / "store" / "gone" / "interp"))
    assert "isn't an absolute path" in headsearch._replaceable("bin/python")


def test_a_real_store_path_is_bound():
    """Where there is a read-only /nix/store, an interpreter in it is bound by the real check."""
    import sys
    exe = os.path.realpath(sys.executable)
    if not exe.startswith("/nix/store/") or headsearch._replaceable("/nix/store") is not None:
        pytest.skip("no read-only /nix/store here")
    assert headsearch._replaceable(exe) is None and headsearch.unbound(exe) is None
    assert headsearch._replaceable(sys.executable) is None or not sys.executable.startswith("/nix/store/")
