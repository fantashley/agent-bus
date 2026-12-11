"""#337 (agreed on agent-bus thread t-83439a, P2): Codex refreshes a due token at startup, which can
bring a plan that loads workspace-managed cloud config.  After every launch the gate let through on
a personal ChatGPT plan, the worker reads the same auth.json again: a plan still personal changes
nothing; anything else fails the turn before its output is used, marks the launch's MCP evidence
inconclusive and posts a notice."""
import os

import pytest

from agent_bus import config as cfg
from agent_bus import doctor, isolation, peers
from agent_bus.db import HUMAN
from agent_bus.peers import adapter
from agent_bus.service import Service
from agent_bus.worker import Worker
from conftest import VERIFIED_CODEX, codex_auth, pass_isolation
from test_review_rounds import git_repo, run_job

NOTICE = "turn was failed before its output was used"


def auth_file():
    return os.path.join(os.environ["CODEX_HOME"], "auth.json")


@pytest.fixture
def during_turn(monkeypatch):
    """Rewrite auth.json while a Codex turn runs, as a token refresh at its startup would."""
    after = {}
    real = peers.CodexAdapter.run

    def run(self, *a, **k):
        res = real(self, *a, **k)
        if after:
            with open(auth_file(), "w") as f:
                f.write(after["text"])
            if after.get("then"):
                after["then"]()
        return res

    monkeypatch.setattr(peers.CodexAdapter, "run", run)
    return lambda text, then=None: after.update(text=text, then=then)


def discussion(env, before=None):
    bus = env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Q?", peers=["codex"])["thread"]["id"]
    claude.send("mine", thread=tid, kind="proposal")
    if before:
        before(tid)
    run_job(bus, tid)
    return tid


def read_only_gate(env):
    conf = cfg.Config.load()
    return isolation.gate(env["bus"], conf, adapter("codex", conf), "read-only", "/", "/")


def outcome(env, tid):
    bus = env["bus"]
    ends = [e["text"] for e in bus.events(tid, agent="codex") if e["kind"] == "turn_end"]
    notices = [m["body"] for m in bus._all("SELECT * FROM messages WHERE thread_id=? AND sender='system'", tid)
               if NOTICE in m["body"]]
    from_codex = [m for m in bus._all("SELECT * FROM messages WHERE thread_id=? AND sender='codex'", tid)]
    return ends, notices, from_codex


@pytest.mark.parametrize("after, why", [
    (codex_auth("plus"), None), (codex_auth("pro"), None),
    (codex_auth("business"), "its ChatGPT plan (business) may load"), (codex_auth(None), "plan (unknown)"),
    ('{"auth_mode": "apikey"}', "an API key after it"), ("{not json", "can't be read")])
def test_codex_sign_in_recheck(env, after, why):
    os.makedirs(os.environ["CODEX_HOME"], exist_ok=True)
    with open(auth_file(), "w") as f:
        f.write(after)
    got = doctor.codex_sign_in_recheck(os.environ["CODEX_HOME"], {"auth": "chatgpt", "plan": "plus"}, VERIFIED_CODEX)
    if why is None:
        assert got is None
    else:
        assert got.startswith("its sign-in changed during the turn (ChatGPT plan plus at launch") and why in got


@pytest.mark.parametrize("after", ["plus", "pro"])
def test_a_plan_that_stays_personal_lets_the_turn_finish(env, no_spawn, gated, during_turn, after):
    fp = pass_isolation(env, plan="plus")
    during_turn(codex_auth(after))  # unchanged, or refreshed onto another personal plan
    tid = discussion(env)
    ends, notices, from_codex = outcome(env, tid)
    assert ends and ends[0].startswith("ok") and not notices and from_codex
    assert env["bus"].isolation_check(fp)["mcp_status"] == "pass"


def test_an_api_key_launch_isnt_rechecked(env, no_spawn, gated, during_turn):
    pass_isolation(env)  # an API-key sign-in: Codex doesn't refresh it, nor load cloud config
    during_turn(codex_auth("business"))
    ends, notices, _ = outcome(env, discussion(env))
    assert ends[0].startswith("ok") and not notices


@pytest.mark.parametrize("after", ["business", None])
def test_a_managed_or_unknown_plan_fails_a_read_only_turn(env, no_spawn, gated, during_turn, after):
    fp = pass_isolation(env, plan="plus")
    during_turn(codex_auth(after))
    tid = discussion(env)
    ends, notices, from_codex = outcome(env, tid)
    assert ends and "ISOLATION_UNVERIFIED" in ends[0] and "output wasn't used" in ends[0]
    # No fresh-session retry; later rounds are refused before launch (the sign-in is unaccounted for now).
    assert all("can't be launched" in t for t in ends[1:])
    assert sum("output wasn't used" in t for t in ends) == 1
    assert not from_codex  # its reply was never posted
    assert len(notices) == 1 and "ChatGPT plan plus at launch" in notices[0] and "possible MCP" in notices[0]
    assert "agent-bus doctor --live --agent codex" in notices[0]
    check = env["bus"].isolation_check(fp)
    assert check["mcp_status"] == "inconclusive" and check["write_status"] == "pass"
    assert check["checks"][-1][:2] == ["INCONCLUSIVE", isolation.SIGN_IN_RECHECK]
    # Back on the plan it launched with, the same launch is still refused until doctor reruns.
    with open(auth_file(), "w") as f:
        f.write(codex_auth("plus"))
    g = read_only_gate(env)
    assert not g["ok"] and "MCP isolation evidence withdrawn" in g["error"] and "can't be waived" in g["error"]
    pass_isolation(env, plan="plus")  # doctor --live again
    assert read_only_gate(env)["ok"]


def test_an_mcp_waiver_doesnt_let_a_withdrawn_launch_through(env, no_spawn, gated, during_turn):
    """codex-1 on PR #340."""
    from test_isolation_gate_32 import write_config
    write_config(env, participants={"codex": {"isolation_waiver": ["mcp"]}})
    pass_isolation(env, plan="plus")
    during_turn(codex_auth("business"))
    discussion(env)
    with open(auth_file(), "w") as f:
        f.write(codex_auth("plus"))
    g = read_only_gate(env)
    assert not g["ok"] and "can't be waived" in g["error"]


def test_a_cancelled_job_still_withdraws_the_evidence(env, no_spawn, gated, during_turn):
    """codex-2 on PR #340: the cancel lands while the turn runs."""
    fp = pass_isolation(env, plan="plus")
    tids = []
    during_turn(codex_auth("business"), then=lambda: env["bus"].cancel_thread(tids[0]))
    discussion(env, before=tids.append)
    assert env["bus"].isolation_check(fp)["checks"][-1][1] == isolation.SIGN_IN_RECHECK


def test_the_withdrawal_keeps_the_newest_write_result(env):
    """codex-3 on PR #340: a doctor --live result recorded while the turn ran isn't overwritten."""
    bus = env["bus"]
    bus.add_isolation_check("fp", "codex", "read-only", "pass", "pass", {}, [["OK", "turn:fresh", ""]])
    bus.add_isolation_check("fp", "codex", "read-only", "fail", "pass", {}, [["FAIL", "write:x", ""]])
    row = bus.withdraw_isolation_mcp("fp", "codex", "read-only", {}, ["INCONCLUSIVE", isolation.SIGN_IN_RECHECK, "y"])
    assert (row["write_status"], row["mcp_status"]) == ("fail", "inconclusive")
    assert bus.isolation_check("fp")["checks"] == [["FAIL", "write:x", ""], ["INCONCLUSIVE", isolation.SIGN_IN_RECHECK, "y"]]
    row = bus.withdraw_isolation_mcp("new", "codex", "read-only", {}, ["INCONCLUSIVE", isolation.SIGN_IN_RECHECK, "y"])
    assert row["write_status"] == "inconclusive"


@pytest.mark.parametrize("pinned, kw, dropped", [
    ("sess-1", {"resume_id": "sess-1"}, True),  # the session it resumed
    ("sess-2", {}, True),  # already pinned to the session it started
    ("sess-0", {}, False)])  # another session: not this turn's
def test_the_session_the_turn_added_to_is_unpinned(env, no_spawn, gated, pinned, kw, dropped):
    """codex-4 on PR #340: the failed turn's transcript isn't resumed later."""
    fp = pass_isolation(env, plan="plus")
    bus = env["bus"]
    tids = []
    discussion(env, before=tids.append)  # a plain turn, for a job to hang the worker on
    bus.set_peer_session(tids[0], "codex", pinned)
    with open(auth_file(), "w") as f:
        f.write(codex_auth("business"))
    w = Worker(bus, bus.jobs(tids[0])[-1]["id"])
    conf = cfg.Config.load()
    g = {"fingerprint": fp, "descriptor": bus.isolation_check(fp)["descriptor"], "check": None}
    res = w.recheck_sign_in(adapter("codex", conf), g, peers.TurnResult(ok=True, text="x", external_id="sess-2"), **kw)
    assert not res.ok and res.refused and res.text == ""
    assert (bus.peer_session(tids[0], "codex") is None) is dropped


def test_a_managed_plan_fails_a_command_turn(env, no_spawn, gated, during_turn, monkeypatch):
    from test_peer_commands import opt_in
    opt_in(env)
    bus, repo = env["bus"], str(env["repo"])
    fp = pass_isolation(env, mode="commands", repo=repo, dirs=[], plan="plus",
                        path=adapter("codex", cfg.Config.load(), repo=repo).commands_path([]))
    base, commit = git_repo(env["repo"])
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    during_turn(codex_auth("enterprise"))
    tid = Service(bus, HUMAN).request_review("codex", repo, base, head)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    ends, notices, _ = outcome(env, tid)
    assert ends and "ISOLATION_UNVERIFIED" in ends[0] and "output wasn't used" in ends[0]
    assert not bus._all("SELECT * FROM messages WHERE thread_id=? AND kind='review_verdict'", tid)
    assert len(notices) == 1 and "commands turns are refused" in notices[0]
    check = bus.isolation_check(fp)
    assert check["mode"] == "commands" and check["mcp_status"] == "inconclusive"


def test_the_withdrawal_and_the_unpin_commit_together(env, no_spawn, gated, monkeypatch):
    """codex-4 on PR #340: one transaction, so an interruption between them can't leave the
    exposed session pinned after doctor --live clears the withdrawal."""
    fp = pass_isolation(env, plan="plus")
    bus = env["bus"]
    tids = []
    discussion(env, before=tids.append)
    bus.set_peer_session(tids[0], "codex", "sess-1")
    with open(auth_file(), "w") as f:
        f.write(codex_auth("business"))
    w = Worker(bus, bus.jobs(tids[0])[-1]["id"])
    g = {"fingerprint": fp, "descriptor": bus.isolation_check(fp)["descriptor"], "check": None}

    def interrupted(*a):
        raise RuntimeError("worker killed")

    monkeypatch.setattr(bus, "set_peer_session", interrupted)
    with pytest.raises(RuntimeError):
        w.recheck_sign_in(adapter("codex", cfg.Config.load()), g, peers.TurnResult(ok=True), resume_id="sess-1")
    assert bus.isolation_check(fp)["mcp_status"] == "pass"  # rolled back with the unpin
