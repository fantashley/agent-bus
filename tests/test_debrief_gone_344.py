"""#344: a debrief whose review's checkout (a jj workspace deleted once its PR merged) is gone
resumes each peer's session in the thread's scratch directory, under the same allowlist."""
import json
import os
import shutil

import pytest

from agent_bus import config as cfg
from agent_bus.db import BusError
from agent_bus.peers import ADAPTERS
from agent_bus.service import Service
from agent_bus.worker import Worker
from test_debrief import calls, reviewed, run_job, without_prompt


def set_repos(env, repos):
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(conf.read_text())
    data["repos"] = repos
    conf.write_text(json.dumps(data))


def test_checkout_state(tmp_path):
    real = os.path.realpath(tmp_path)
    repo = os.path.join(real, "p", "r")
    os.makedirs(repo)
    assert cfg.checkout_state(repo) == "present"
    shutil.rmtree(repo)
    assert cfg.checkout_state(repo) == "gone"
    # A symlink at the path, even to a real directory, or a file: never followed.
    os.makedirs(os.path.join(real, "elsewhere"))
    os.symlink(os.path.join(real, "elsewhere"), repo)
    assert cfg.checkout_state(repo) == "replaced"
    os.unlink(repo)
    open(repo, "w").close()
    assert cfg.checkout_state(repo) == "replaced"
    os.unlink(repo)
    # A parent moved and replaced by a symlink: the stored path resolves elsewhere, there or not.
    os.rename(os.path.join(real, "p"), os.path.join(real, "q"))
    os.symlink(os.path.join(real, "q"), os.path.join(real, "p"))
    assert cfg.checkout_state(repo) == "replaced"
    os.makedirs(os.path.join(real, "q", "r"))
    assert cfg.checkout_state(repo) == "replaced"
    # A missing path under an ancestor that is now a file (codex-1) or a dangling symlink.
    os.unlink(os.path.join(real, "p"))
    open(os.path.join(real, "p"), "w").close()
    assert cfg.checkout_state(repo) == "replaced"
    os.unlink(os.path.join(real, "p"))
    os.symlink(os.path.join(real, "nowhere"), os.path.join(real, "p"))
    assert cfg.checkout_state(repo) == "replaced"


def test_every_harness_resumes_elsewhere():
    """Copilot's with -C (live probe, 1.0.125, #225)."""
    assert {a: ad.resumes_elsewhere for a, ad in ADAPTERS.items()} == {
        "claude": True, "codex": True, "antigravity": True, "copilot": True}


@pytest.fixture
def copilot_stays(monkeypatch):
    """A harness not known to resume a session elsewhere: none is now, so Copilot stands in."""
    monkeypatch.setattr(ADAPTERS["copilot"], "resumes_elsewhere", False)


@pytest.mark.parametrize("reviewer", ["claude", "codex", "antigravity", "copilot"])
def test_a_debrief_resumes_in_scratch_once_the_checkout_is_gone(env, no_spawn, reviewer):
    svc, tid, _ = reviewed(env, reviewer)
    bus = env["bus"]
    session = bus.peer_session(tid, reviewer)
    review = [c for c in calls(env) if c["agent"] == reviewer][-1]
    shutil.rmtree(env["repo"])
    assert svc.debrief(tid)["peers"] == [reviewer]
    run_job(bus, tid)
    debrief = [c for c in calls(env) if c["agent"] == reviewer][-1]
    assert debrief is not review and session in debrief["argv"]  # resumed, never a fresh session
    scratch = os.path.realpath(cfg.state_dir() / "scratch" / tid)
    assert debrief["cwd"] == scratch
    assert str(env["repo"]) not in " ".join(without_prompt(debrief["argv"]))
    assert f"The checkout this thread ran in ({os.path.realpath(env['repo'])}) is gone" in debrief["prompt"]
    d = [m for m in bus.history(tid)["messages"] if m["kind"] == "debrief"]
    assert len(d) == 1 and d[0]["sender"] == reviewer
    assert bus.thread(tid)["status"] == "resolved"


@pytest.mark.parametrize("reviewer", ["claude", "codex", "copilot"])
def test_a_present_checkout_is_not_where_a_debrief_starts(env, no_spawn, reviewer):
    """codex-2: never launched in the checkout's path, so a swap after any check can't redirect it."""
    svc, tid, _ = reviewed(env, reviewer)
    svc.debrief(tid)
    run_job(env["bus"], tid)
    debrief = calls(env)[-1]
    assert debrief["cwd"] == os.path.realpath(cfg.state_dir() / "scratch" / tid)
    assert "is gone" not in debrief["prompt"]


def test_a_harness_not_known_to_resume_elsewhere_debriefs_in_a_present_checkout(env, no_spawn, copilot_stays):
    svc, tid, _ = reviewed(env, "copilot")
    svc.debrief(tid)
    run_job(env["bus"], tid)
    assert calls(env)[-1]["cwd"] == os.path.realpath(env["repo"])


def test_a_harness_not_known_to_resume_elsewhere_is_refused_when_the_checkout_goes(env, no_spawn,
                                                                                   copilot_stays):
    """codex-3: the worker checks the harness again; the other peers would go on."""
    svc, tid, _ = reviewed(env, "copilot")
    svc.debrief(tid)
    shutil.rmtree(env["repo"])
    n = len(calls(env))
    bus = env["bus"]
    assert Worker(bus, bus.jobs(tid)[-1]["id"]).run() == 0
    assert len(calls(env)) == n
    assert not [m for m in bus.history(tid)["messages"] if m["kind"] == "debrief"]
    notice = bus.history(tid)["messages"][-1]["body"]
    assert "copilot gave no debrief" in notice and "isn't known to resume a session outside" in notice
    assert "It was resumed in the thread's scratch directory" not in notice


def test_a_harness_not_known_to_resume_elsewhere_gets_a_debrief_error(env, no_spawn, copilot_stays):
    svc, tid, _ = reviewed(env, "copilot")
    shutil.rmtree(env["repo"])
    jobs = len(env["bus"].jobs(tid))
    for peers in (None, ["copilot"]):
        with pytest.raises(BusError) as e:
            svc.debrief(tid, peers=peers)
        assert e.value.code == "DEBRIEF_UNAVAILABLE"
        assert "isn't known to resume a session outside the directory it ran in" in e.value.message
        assert "recreate that checkout at the same path" in e.value.message
    assert len(env["bus"].jobs(tid)) == jobs


def test_a_gone_checkout_must_still_be_allow_listed(env, no_spawn):
    svc, tid, _ = reviewed(env, "codex")
    shutil.rmtree(env["repo"])
    set_repos(env, [])
    with pytest.raises(BusError) as e:
        Service(env["bus"], svc.agent, svc.session_id).debrief(tid)
    assert e.value.code == "REPO_NOT_ALLOWED"


@pytest.mark.parametrize("what", ["symlink", "file"])
def test_a_replaced_checkout_is_refused_not_followed(env, no_spawn, what):
    svc, tid, _ = reviewed(env, "codex")
    other = env["tmp"] / "other"
    other.mkdir()
    shutil.rmtree(env["repo"])
    if what == "symlink":
        os.symlink(other, env["repo"])
        set_repos(env, [str(env["repo"]), str(other)])  # even when the target is allow-listed too
    else:
        env["repo"].write_text("")
    n, jobs = len(calls(env)), len(env["bus"].jobs(tid))
    with pytest.raises(ValueError) as e:
        Service(env["bus"], svc.agent, svc.session_id).debrief(tid)
    assert "no longer holds the checkout" in str(e.value)
    assert len(calls(env)) == n and len(env["bus"].jobs(tid)) == jobs


def test_a_checkout_replaced_after_the_request_runs_in_scratch(env, no_spawn):
    """The worker decides again: a path replaced between the request and the turn isn't followed."""
    svc, tid, _ = reviewed(env, "codex")
    svc.debrief(tid)
    other = env["tmp"] / "other"
    other.mkdir()
    shutil.rmtree(env["repo"])
    os.symlink(other, env["repo"])
    bus = env["bus"]
    assert Worker(bus, bus.jobs(tid)[-1]["id"]).run() == 0
    assert calls(env)[-1]["cwd"] == os.path.realpath(cfg.state_dir() / "scratch" / tid)


def test_a_checkout_path_with_the_path_separator_is_not_where_a_debrief_starts(env, no_spawn):
    """codex-2: the debrief's directory doesn't depend on PATH anchoring; nor is the CLI looked up
    or probed in the checkout."""
    repo = env["tmp"] / "re:po"
    repo.mkdir()
    set_repos(env, [str(repo)])
    env["repo"] = repo
    svc, tid, _ = reviewed(env, "codex")
    svc.debrief(tid)
    run_job(env["bus"], tid)
    debrief = calls(env)[-1]
    scratch = os.path.realpath(cfg.state_dir() / "scratch" / tid)
    assert debrief["cwd"] == scratch and str(repo) not in " ".join(without_prompt(debrief["argv"]))
    assert str(repo) not in debrief["argv"][debrief["argv"].index("-C") + 1]


def test_a_state_dir_with_the_path_separator_still_debriefs_a_gone_checkout(env, no_spawn, monkeypatch):
    """codex-4: a harness that resumes anywhere is never refused for where scratch is."""
    svc, tid, _ = reviewed(env, "codex")
    monkeypatch.setenv("XDG_STATE_HOME", str(env["tmp"] / "st:ate"))
    shutil.rmtree(env["repo"])
    svc.debrief(tid)
    run_job(env["bus"], tid)
    assert calls(env)[-1]["cwd"] == os.path.realpath(cfg.state_dir() / "scratch" / tid)
    assert [m for m in env["bus"].history(tid)["messages"] if m["kind"] == "debrief"]


def test_a_checkout_relative_cli_still_debriefs_from_scratch(env, no_spawn, monkeypatch):
    """codex-5: the CLI, through a relative PATH entry, is still found from a present checkout,
    while the peer runs in scratch."""
    repo = env["repo"]
    mark = env["tmp"] / "helper.log"
    tools = repo / "tools"
    tools.mkdir()
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(conf.read_text())
    real = data["peers"]["codex"]["command"]
    (tools / "fake-codex").write_text(f"#!/bin/sh\necho ran >> {mark}\nexec {real} \"$@\"\n")
    (tools / "fake-codex").chmod(0o755)
    data["peers"]["codex"]["command"] = "fake-codex"
    conf.write_text(json.dumps(data))
    monkeypatch.chdir(repo)  # where availability looks it up
    monkeypatch.setenv("PATH", "tools" + os.pathsep + os.environ["PATH"])
    svc, tid, _ = reviewed(env, "codex")
    before = len(mark.read_text().split())
    svc.debrief(tid)
    run_job(env["bus"], tid)
    assert len(mark.read_text().split()) > before
    assert calls(env)[-1]["cwd"] == os.path.realpath(cfg.state_dir() / "scratch" / tid)
    assert [m for m in env["bus"].history(tid)["messages"] if m["kind"] == "debrief"]


def test_an_explicit_relative_cli_in_a_checkout_with_the_path_separator(env, no_spawn, monkeypatch):
    """codex-5: `./tools/x` resolves from a present checkout whatever its path holds."""
    repo = env["tmp"] / "re:po"
    (repo / "tools").mkdir(parents=True)
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(conf.read_text())
    real = data["peers"]["codex"]["command"]
    (repo / "tools" / "fake-codex").write_text(f"#!/bin/sh\nexec {real} \"$@\"\n")
    (repo / "tools" / "fake-codex").chmod(0o755)
    data["peers"]["codex"]["command"] = "./tools/fake-codex"
    data["repos"] = [str(repo)]
    conf.write_text(json.dumps(data))
    monkeypatch.chdir(repo)  # where availability looks it up
    env["repo"] = repo
    svc, tid, _ = reviewed(env, "codex")
    svc.debrief(tid)
    run_job(env["bus"], tid)
    assert calls(env)[-1]["cwd"] == os.path.realpath(cfg.state_dir() / "scratch" / tid)
    assert [m for m in env["bus"].history(tid)["messages"] if m["kind"] == "debrief"]


def test_every_version_probe_of_a_debrief_runs_in_scratch(env, no_spawn, monkeypatch):
    """codex-6: the worker's and the isolation gate's alike, cached or not."""
    from agent_bus import isolation, peers
    svc, tid, _ = reviewed(env, "codex")
    svc.debrief(tid)
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex"}))  # the gate describes the launch too
    ran = []
    monkeypatch.setattr(env["bus"], "cli_version", lambda key: None)  # every lookup misses
    monkeypatch.setattr(env["bus"], "set_cli_version", lambda *a: None)
    monkeypatch.setattr(peers, "probe_version", lambda launch, cwd=None: ran.append(cwd) or "codex-cli 0.0.0")
    run_job(env["bus"], tid)
    assert len(ran) >= 2 and set(ran) == {os.path.realpath(cfg.state_dir() / "scratch" / tid)}


def test_identity_and_launch_search_the_same_path(env, tmp_path, monkeypatch):
    """codex-7: with the PATH separator in the CLI's base, the gate's identity lookup and the
    launch's PATH skip the same relative entries, and an all-relative PATH never becomes empty."""
    from agent_bus import peers
    from agent_bus.config import Config
    base = tmp_path / "re:po"
    (base / "tools").mkdir(parents=True)
    bindir = tmp_path / "xbin"
    bindir.mkdir()
    for d in (base / "tools", bindir):
        (d / "x-cli").write_text("#!/bin/sh\n")
        (d / "x-cli").chmod(0o755)
    monkeypatch.setenv("PATH", f"tools{os.pathsep}{bindir}")
    assert peers.path_dirs(os.environ["PATH"], str(base)) == [str(bindir)]
    assert peers.cli_identity("x-cli", str(base))[0] == str(bindir / "x-cli")
    ad = peers.adapter("codex", Config.load())
    ad.launch_dir = str(base)
    assert ad.anchored({"PATH": os.environ["PATH"]})["PATH"] == str(bindir)
    assert ad.anchored({"PATH": "tools"})["PATH"] == os.defpath
    assert peers.path_dirs("tools", str(tmp_path)) == [str(tmp_path / "tools")]  # no separator: anchored
