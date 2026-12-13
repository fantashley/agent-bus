"""#17 stage 2, PR 2: Codex writable turns (docs/design/writable-participants.md): a change job runs
one contained Codex turn in its thread's workspace, quiesces its scope, and publishes the workspace
as refs/agent-bus/<thread>/<n>; a revision resumes the same session in the same workspace."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_bus import broker, changes, isolation, livecheck, peers, provenance, snapshot, writable
from agent_bus import config as cfg
from agent_bus.db import HUMAN, BusError
from agent_bus.peers import adapter, credential_paths
from agent_bus.worker import Worker

# Writable participants are Linux-only (O_PATH, cgroup v2 scopes, /proc/self/mountinfo).
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="writable participants are Linux-only")

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def git(repo, *args):
    return subprocess.run([*GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def set_conf(env, **extra):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(path.read_text())
    data.update(extra)
    path.write_text(json.dumps(data))
    return cfg.Config.load()


class FakeScopes:
    """Stands in for systemd scopes where a test needs none (the Nix build sandbox has no user
    manager): the CLI runs as it is, "contained" in a scope that is always empty afterwards."""

    def __init__(self, monkeypatch):
        self.contained, self.quiesced, self.quiet, self.seen = True, [], True, True
        monkeypatch.setattr(writable, "cgroup_problems", lambda: [])
        # No scope, but the real launch fence: the CLI starts only once the worker says "go".
        monkeypatch.setattr(writable, "contained_command", lambda unit, argv, fence_fd=None:
                            argv if fence_fd is None else writable.fence_command(fence_fd, argv))
        monkeypatch.setattr(writable, "scope_dir",
                            lambda pid, unit, wait_s=10.0: f"/sys/fs/cgroup/fake/{unit}.scope" if self.seen else None)
        monkeypatch.setattr(writable, "contained",
                            lambda pid, unit, wait_s=10.0: f"/sys/fs/cgroup/fake/{unit}.scope" if self.contained else None)
        monkeypatch.setattr(writable, "populated", lambda d: False)

        def quiesce(d, wait_s=10.0):
            self.quiesced.append(d)
            return self.quiet
        monkeypatch.setattr(writable, "quiesce", quiesce)


@pytest.fixture
def wc(env, tmp_path, monkeypatch, no_spawn):
    """A git repo whose own entry lets codex write (peer_writes, peer_commands), a writable root
    the tests accept, and fake scopes."""
    bus, repo = env["bus"], env["repo"]
    git(repo, "init", "-q")
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "README.md").write_text("hi\n")
    (repo / ".codex").mkdir()
    (repo / ".codex" / "keep.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    root = tmp_path / "wroot"
    root.mkdir()
    monkeypatch.setattr(writable, "check_root", lambda conf, checkout=None: os.path.realpath(root))
    conf = set_conf(env, writable_root=str(root), writable_root_bytes=1 << 30,
                    repos=[{"path": str(repo), "peer_commands": True, "peer_writes": ["codex"]}])
    scopes = FakeScopes(monkeypatch)
    # Starting and revising a change are the human's (PR 3): what `agent-bus change` sets.
    bus.human_provenance = provenance.collect("change start")
    return {"bus": bus, "repo": repo, "base": base, "root": root, "conf": conf, "scopes": scopes, "env": env}


def matching(pattern: str) -> list[int]:
    """Pids whose command line contains ``pattern`` (pgrep -f, which the Nix build sandbox lacks)."""
    pids = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and int(d.name) != os.getpid():
            try:
                cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if pattern in cmd:
                pids.append(int(d.name))
    return pids


def kill_matching(pattern: str) -> None:
    for pid in matching(pattern):
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def run_job(bus, tid, code=0):
    rc = Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert rc == code, (bus.jobs(tid)[-1]["error"], bus.history(tid)["messages"][-1]["body"])


def proposals(bus, tid):
    return [m for m in bus.history(tid)["messages"] if m["kind"] == "change_proposal"]


def codex_calls(env):
    return [c for c in map(json.loads, env["log"].read_text().splitlines()) if c["agent"] == "codex"]


def tree(repo, commit):
    return {line.split("\t", 1)[1]: line.split()[0] for line in git(repo, "ls-tree", "-r", commit).splitlines()}


def show(repo, commit, path):
    return git(repo, "show", f"{commit}:{path}")


EDIT = ('if [ -n "$FAKE_RESUMED" ]; then echo second >> notes.txt; else echo first > notes.txt; '
        'echo "hi there" > README.md; fi')


# ---------------------------------------------------------------- the first deliverable

def test_start_resume_and_revision_2_publish_whole_changes_on_the_base(wc, monkeypatch):
    bus, repo, base = wc["bus"], wc["repo"], wc["base"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    head_before = git(repo, "rev-parse", "HEAD")
    t, job = changes.start(bus, wc["conf"], str(repo), base, "codex", "Add notes.txt and greet in README.")
    assert t["kind"] == "change" and t["initiator"] == HUMAN and t["refs"] == {"base": base, "participant": "codex"}
    run_job(bus, t["id"])
    [p1] = proposals(bus, t["id"])
    d1 = p1["data"]
    assert d1["ref"] == f"refs/agent-bus/{t['id']}/1" and d1["n"] == 1 and d1["base"] == base and not d1["partial"]
    c1 = d1["commit"]
    assert git(repo, "rev-parse", d1["ref"]) == c1 and git(repo, "rev-parse", f"{c1}^") == base
    assert show(repo, c1, "notes.txt") == "first" and show(repo, c1, "README.md") == "hi there"
    ws = bus.workspace(t["id"])["path"]
    assert (Path(ws) / "notes.txt").read_text() == "first\n"  # kept between jobs

    job2 = changes.revise(bus, wc["conf"], t["id"], "Append a second line.")
    run_job(bus, t["id"])
    [_, p2] = proposals(bus, t["id"])
    d2 = p2["data"]
    assert d2["ref"] == f"refs/agent-bus/{t['id']}/2" and d2["n"] == 2 and job2["kind"] == "change"
    # A whole change from the base, every turn's edits in it, in the same workspace.
    assert git(repo, "rev-parse", f"{d2['commit']}^") == base
    assert show(repo, d2["commit"], "notes.txt") == "first\nsecond" and show(repo, d2["commit"], "README.md") == "hi there"
    assert bus.workspace(t["id"])["path"] == ws
    calls = codex_calls(wc["env"])
    assert "resume" not in calls[-2]["argv"]
    first_session = calls[-2]["argv"]
    resumed = calls[-1]["argv"]
    assert resumed[resumed.index("exec") + 1:resumed.index("exec") + 4] == ["-C", ws, "resume"]
    assert git(repo, "rev-parse", "HEAD") == head_before  # the user's checkout untouched
    assert not git(repo, "branch", "--list", "agent-bus*")
    # Each run was contained and its scope emptied.
    assert len(wc["scopes"].quiesced) == 2 and first_session


def test_the_prompts_carry_the_rules_and_the_human_instructions(wc, monkeypatch):
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "Fix the README typo.")
    run_job(bus, t["id"])
    changes.revise(bus, wc["conf"], t["id"], "Now also add a line.")
    run_job(bus, t["id"])
    first, second = [c["prompt"] for c in codex_calls(wc["env"])][-2:]
    for p in (first, second):
        assert "Run no git, jj or other version-control commands that write" in p
        assert "targeted checks only" in p and "20 minutes" in p and "10 MiB" in p
    assert f"at commit {wc['base']}" in first and "~~~~instructions\nFix the README typo.\n~~~~" in first
    assert f"refs/agent-bus/{t['id']}/1" in first
    assert "asks for a revision" in second and f"change\n2 (refs/agent-bus/{t['id']}/2)" in second
    assert "Now also add a line." in second and "Fix the README typo." not in second


# ---------------------------------------------------------------- opt-in and limits

def test_writing_needs_the_repos_own_entry_peer_commands_and_codex(wc, env, tmp_path):
    repo, base, bus = str(wc["repo"]), wc["base"], wc["bus"]
    # A parent entry's peer_writes is never inherited.
    conf = set_conf(env, repos=[{"path": str(tmp_path), "peer_commands": True, "peer_writes": ["codex"]}])
    assert conf.peer_writes(repo) == [] and conf.peer_writes(str(tmp_path)) == ["codex"]
    with pytest.raises(BusError) as e:
        changes.start(bus, conf, repo, base, "codex", "x")
    assert e.value.code == "PEER_WRITES_OFF"
    conf = set_conf(env, repos=[{"path": repo, "peer_writes": ["codex"]}])  # no peer_commands
    assert conf.peer_writes(repo) == []
    conf = set_conf(env, repos=[{"path": repo, "peer_commands": True, "peer_writes": ["codex", "claude"]}])
    with pytest.raises(BusError) as e:
        changes.start(bus, conf, repo, base, "claude", "x")
    assert e.value.code == "PEER_WRITE_UNSUPPORTED"
    with pytest.raises(ValueError, match="peer_writes must be a list"):
        set_conf(env, repos=[{"path": repo, "peer_writes": "codex"}])


def test_the_job_checks_the_opt_in_again(wc, env):
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    set_conf(env, repos=[{"path": str(wc["repo"]), "peer_commands": True}])
    run_job(bus, t["id"], code=1)
    assert bus.thread(t["id"])["status"] == "needs_human" and not proposals(bus, t["id"])
    assert bus.jobs(t["id"])[-1]["error"].startswith("not run: PEER_WRITES_OFF")
    assert not env["log"].exists() and bus.workspace(t["id"]) is None


def test_cgroup_scopes_are_required(wc, monkeypatch):
    monkeypatch.setattr(writable, "cgroup_problems", lambda: ["no systemd user manager is reachable"])
    with pytest.raises(BusError) as e:
        changes.start(wc["bus"], wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    assert e.value.code == "CGROUP_UNAVAILABLE"


def test_limits_open_threads_revisions_and_turn_time(wc, monkeypatch):
    bus, conf, repo, base = wc["bus"], wc["conf"], str(wc["repo"]), wc["base"]
    with pytest.raises(BusError, match="30 s to 60 minutes"):
        changes.start(bus, conf, repo, base, "codex", "x", timeout_s=3601)
    with pytest.raises(BusError) as e:
        changes.start(bus, conf, repo, "f" * 40, "codex", "x")
    assert e.value.code == "REVISION_NOT_FOUND"
    t1, _ = changes.start(bus, conf, repo, base, "codex", "x")
    changes.start(bus, conf, repo, base, "codex", "y")
    with pytest.raises(BusError) as e:
        changes.start(bus, conf, repo, base, "codex", "z")
    assert e.value.code == "THREAD_LIMIT_REACHED"
    with pytest.raises(BusError) as e:
        changes.revise(bus, conf, t1["id"], "again")  # its first job hasn't run
    assert e.value.code == "THREAD_BUSY"
    for _ in range(changes.MAX_REVISIONS + 1):
        run_job(bus, t1["id"])
        if len(bus.jobs(t1["id"])) <= changes.MAX_REVISIONS:
            changes.revise(bus, conf, t1["id"], "again")
    with pytest.raises(BusError) as e:
        changes.revise(bus, conf, t1["id"], "one too many")
    assert e.value.code == "THREAD_LIMIT_REACHED"


# ---------------------------------------------------------------- end of a turn

def test_a_turn_that_times_out_is_published_as_partial(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo partial > notes.txt")
    monkeypatch.setenv("FAKE_CODEX_SLEEP", "120")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x", timeout_s=30)
    run_job(bus, t["id"])
    assert "Your turn has 30 seconds." in codex_calls(wc["env"])[-1]["prompt"]
    [p] = proposals(bus, t["id"])
    assert p["data"]["partial"] is True and p["data"]["partial_reason"] == "the turn hit its time limit"
    assert show(wc["repo"], p["data"]["commit"], "notes.txt") == "partial"
    assert wc["scopes"].quiesced  # captured only after the scope was emptied


def test_a_cancelled_turn_publishes_nothing(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo edit > notes.txt")
    monkeypatch.setenv("FAKE_CODEX_SLEEP", "60")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")

    def cancel():
        ws = None
        for _ in range(300):
            ws = bus.workspace(t["id"])
            if ws and (Path(ws["path"]) / "notes.txt").exists():
                break
            time.sleep(0.05)
        from agent_bus.service import Service
        Service(bus, HUMAN).cancel(t["id"])
    th = threading.Thread(target=cancel)
    th.start()
    started = time.time()
    run_job(bus, t["id"])
    th.join()
    assert time.time() - started < 40
    assert bus.jobs(t["id"])[-1]["status"] == "cancelled"
    assert not proposals(bus, t["id"]) and not bus.publications(t["id"])
    assert not git(wc["repo"], "for-each-ref", "refs/agent-bus/")
    assert wc["scopes"].quiesced


def test_a_cancel_racing_publication_lands_before_the_intent_or_after_it(wc):
    bus = wc["bus"]
    t, job = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    from agent_bus.service import Service
    Service(bus, HUMAN).cancel(t["id"])
    with pytest.raises(BusError) as e:  # before: no intent, so nothing published
        bus.begin_publication(job["id"], t["id"], "codex", wc["base"], 1, 2, "/r", "/g", 3, 4)
    assert e.value.code == "CANCELLED" and bus.publication(job["id"]) is None


def test_a_scope_that_wont_empty_parks_the_thread_and_captures_nothing(wc, monkeypatch):
    bus = wc["bus"]
    wc["scopes"].quiet = False
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo edit > notes.txt")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert bus.thread(t["id"])["status"] == "needs_human"
    assert not bus.publications(t["id"]) and "nothing was captured" in bus.history(t["id"])["messages"][-1]["body"]


def test_a_turn_that_cant_be_contained_is_ended_and_refused(wc, monkeypatch):
    bus = wc["bus"]
    wc["scopes"].contained = False
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo edit > notes.txt")
    monkeypatch.setenv("FAKE_CODEX_SLEEP", "30")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert not bus.publications(t["id"]) and wc["scopes"].quiesced
    assert any("couldn't be contained" in e["text"] for e in bus.events(t["id"]))


def test_a_scope_never_seen_parks_the_thread(wc, monkeypatch):
    bus = wc["bus"]
    wc["scopes"].seen = False
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert bus.thread(t["id"])["status"] == "needs_human" and not bus.publications(t["id"])


def test_a_failed_turn_publishes_nothing_and_keeps_the_workspace(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_BEHAVIOUR", "silent")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert not bus.publications(t["id"]) and bus.workspace(t["id"]) is not None
    assert "nothing was published" in bus.history(t["id"])["messages"][-1]["body"]


# ---------------------------------------------------------------- between turns

def test_a_codex_config_change_refuses_the_resume(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo 'sqlite_home = \"/tmp/x\"' > .codex/config.toml")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    rec = bus.workspace(t["id"])
    assert writable.codex_config_changes(rec) == [".codex/config.toml: added"]
    changes.revise(bus, wc["conf"], t["id"], "again")
    n = len(codex_calls(wc["env"]))
    run_job(bus, t["id"], code=1)
    assert len(codex_calls(wc["env"])) == n  # Codex never ran in it
    assert bus.thread(t["id"])["status"] == "needs_human" and ".codex/" in bus.history(t["id"])["messages"][-1]["body"]


def test_codex_config_changes_are_read_without_following_links(wc):
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    snap = snapshot.ensure(str(wc["repo"]), t["id"], wc["base"], wc["base"], 10**9)
    snapshot.release(snap.hold)
    rec = writable.make_workspace(bus, wc["conf"], t["id"], str(wc["repo"]), wc["base"], snap)
    ws = Path(rec["path"])
    assert writable.codex_config_changes(rec) == []
    (ws / ".codex" / "keep.txt").unlink()
    (ws / ".codex" / "keep.txt").symlink_to("/etc/passwd")
    os.chmod(ws / ".codex", 0o700)
    assert writable.codex_config_changes(rec) == [".codex/keep.txt: a link (Codex would read where it leads)"]
    shutil.rmtree(ws / ".codex")
    assert writable.codex_config_changes(rec) == [".codex/keep.txt: removed"]
    (ws / "elsewhere").mkdir()
    (ws / "elsewhere" / "keep.txt").write_text("base\n")
    (ws / ".codex").symlink_to("elsewhere")  # the same content, by a link: refused all the same
    assert writable.codex_config_changes(rec)[0] == ".codex: a link (Codex would read where it leads)"


def test_a_gone_workspace_is_rebuilt_from_the_last_proposal_with_a_notice(wc, monkeypatch):
    bus, repo = wc["bus"], wc["repo"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT + '; mkdir -p empty __pycache__; echo z > __pycache__/x.pyc')
    t, _ = changes.start(bus, wc["conf"], str(repo), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    old = bus.workspace(t["id"])
    shutil.rmtree(old["tdir"])
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo second >> notes.txt; ls -A > listing.txt")
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    new = bus.workspace(t["id"])
    assert new["tdir"] != old["tdir"] and new["base"] == wc["base"]
    listing = (Path(new["path"]) / "listing.txt").read_text().split()
    assert "__pycache__" not in listing and "empty" not in listing  # left out of the commit
    prompt = codex_calls(wc["env"])[-1]["prompt"]
    assert "agent-bus made it again from your last published change" in prompt
    assert f"refs/agent-bus/{t['id']}/1" in prompt and "resume" in codex_calls(wc["env"])[-1]["argv"]
    [_, p2] = proposals(bus, t["id"])
    assert show(repo, p2["data"]["commit"], "notes.txt") == "first\nsecond"
    assert git(repo, "rev-parse", f"{p2['data']['commit']}^") == wc["base"]


def test_a_workspace_gone_before_anything_was_published_starts_a_fresh_session(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_BEHAVIOUR", "silent")  # the first turn fails: nothing published
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    bus.set_peer_session(t["id"], "codex", "stale-session")
    shutil.rmtree(bus.workspace(t["id"])["tdir"])
    monkeypatch.delenv("FAKE_BEHAVIOUR")
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    call = codex_calls(wc["env"])[-1]
    assert "resume" not in call["argv"] and "earlier instructions" not in call["prompt"]
    assert len(proposals(bus, t["id"])) == 1


def test_a_workspace_over_its_cap_is_refused_discarded_and_rebuilt(wc, monkeypatch):
    bus, repo = wc["bus"], wc["repo"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    t, _ = changes.start(bus, wc["conf"], str(repo), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    monkeypatch.setattr(writable, "MAX_FILES", 2)
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    assert bus.workspace(t["id"]) is None and len(proposals(bus, t["id"])) == 1
    assert "was discarded" in bus.history(t["id"])["messages"][-1]["body"]
    monkeypatch.setattr(writable, "MAX_FILES", 20_000)
    monkeypatch.setenv("FAKE_CODEX_EDIT", "echo third >> notes.txt")
    changes.revise(bus, wc["conf"], t["id"], "once more")
    run_job(bus, t["id"])
    p = proposals(bus, t["id"])[-1]["data"]
    assert p["n"] == 3 and show(repo, p["commit"], "notes.txt") == "first\nthird"


def test_a_replaced_checkout_refuses_the_job(wc, tmp_path):
    bus, repo = wc["bus"], wc["repo"]
    t, _ = changes.start(bus, wc["conf"], str(repo), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    changes.revise(bus, wc["conf"], t["id"], "again")
    os.rename(repo, tmp_path / "moved")
    shutil.copytree(tmp_path / "moved", repo, symlinks=True)
    run_job(bus, t["id"], code=1)
    assert bus.thread(t["id"])["status"] == "needs_human" and len(proposals(bus, t["id"])) == 1


# ---------------------------------------------------------------- privacy and the turn's own sandbox

def test_every_command_turn_masks_the_writable_root(wc):
    root = os.path.realpath(wc["root"])
    assert root in credential_paths() and root in broker.masked_paths(wc["conf"])


def test_a_writable_turn_writes_only_its_workspace_with_capped_files(wc):
    ad = adapter("codex", wc["conf"], repo=str(wc["repo"]))
    ws = os.path.join(os.path.realpath(wc["root"]), "bus", "t-x-1", "ws")
    ad.commands = {"copy": ws, "network": False, "tag": "j-1", "writable": True}
    args = ad.command_args()
    fs = next(a for a in args if a.startswith(f"permissions.{peers.CODEX_PROFILE}.filesystem="))
    assert f'"{os.path.realpath(wc["root"])}"="none"' in fs and f'"{ws}"="write"' in fs
    policy = next(a for a in args if a.startswith("shell_environment_policy.set="))
    assert str(peers.WRITABLE_SHELL_STARTUP) in policy


def test_the_startup_file_caps_each_file_at_the_commit_cap(tmp_path):
    text = peers.WRITABLE_SHELL_STARTUP.read_text()
    assert f"ulimit -f {writable.MAX_FILE_BYTES // 1024} " in text and f"ulimit -f {writable.MAX_FILE_BYTES // 512} " in text
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    out = subprocess.run([bash, "-c", f"head -c {writable.MAX_FILE_BYTES + 4096} /dev/zero > big; echo $?; "
                                      "ulimit -f unlimited || echo STUCK"],
                         cwd=tmp_path, env={"BASH_ENV": str(peers.WRITABLE_SHELL_STARTUP), "PATH": os.environ["PATH"]},
                         capture_output=True, text=True)
    assert (tmp_path / "big").stat().st_size == writable.MAX_FILE_BYTES and "STUCK" in out.stdout


# ---------------------------------------------------------------- the launch gate

def test_a_writable_launch_needs_its_own_live_check(wc, gated, monkeypatch):
    from conftest import pass_isolation
    monkeypatch.setattr(isolation, "_containment", lambda bus: {"contained": True, "file_cap": 1})
    bus, repo = wc["bus"], str(wc["repo"])
    pass_isolation(wc["env"], mode="commands", repo=repo)  # a commands turn's evidence isn't enough
    t, _ = changes.start(bus, wc["conf"], repo, wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert not proposals(bus, t["id"]) and not codex_calls_or_none(wc["env"])
    assert "ISOLATION_UNVERIFIED: codex's writable turns" in bus.history(t["id"])["messages"][-1]["body"]
    pass_isolation(wc["env"], mode="writable", repo=repo)
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    assert len(proposals(bus, t["id"])) == 1


def codex_calls_or_none(env):
    return codex_calls(env) if env["log"].exists() else []


def test_the_writable_launch_is_described_with_its_containment(wc, monkeypatch):
    monkeypatch.setattr(isolation, "_containment", lambda bus: {"contained": False, "why": "no scope"})
    ad = adapter("codex", wc["conf"], repo=str(wc["repo"]))
    desc, problems = isolation.describe(wc["bus"], ad, "writable", str(wc["repo"]), str(wc["repo"]))
    assert desc["mode"] == "writable" and desc["network"] is not None and "containment" in desc
    assert any("containment can't be fingerprinted" in p for p in problems)
    profs = livecheck.profiles(wc["bus"], wc["conf"], "codex", [str(wc["repo"])])
    assert [p["mode"] for p in profs].count("writable") == 1


def test_a_head_build_must_know_writable_turns(wc):
    from agent_bus import headbuild
    assert "writable" in headbuild.FEATURES and wc["conf"].uses_peer_writes()


# ---------------------------------------------------------------- real scopes (this host)

def _scopes_here() -> bool:
    """A real contained run works here: systemd user scopes, and the unprivileged user and cgroup
    namespaces inside them (Ubuntu 24.04's AppArmor default refuses those, as on GitHub's runners)."""
    real = Path(writable.__file__)  # noqa: F841 - the module under test, unpatched here
    if sys.platform != "linux" or writable.cgroup_problems():
        return False
    try:
        return subprocess.run(writable.contained_command(writable.scope_unit("test-probe"), ["true"]),
                              capture_output=True, timeout=30).returncode == 0
    except Exception:  # no unshare (BusError), no systemd-run, a hang
        return False


@pytest.mark.skipif(not _scopes_here(), reason="no systemd user scopes on this host")
def test_a_contained_process_is_in_its_own_scope_and_cgroup_namespace_and_quiesced(tmp_path):
    unit = writable.scope_unit("test-contained")
    out = tmp_path / "writer"
    script = (f"setsid sh -c 'while :; do echo x >> {out}; sleep 0.05; done' </dev/null >/dev/null 2>&1 & "
              "cat /proc/self/cgroup; sleep 30")
    proc = subprocess.Popen(writable.contained_command(unit, ["sh", "-c", script]), stdout=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        d = writable.contained(proc.pid, unit)
        assert d is not None and d.endswith(f"/{unit}.scope")
        assert proc.stdout.readline().strip() == "0::/"  # its own cgroup namespace
        os.killpg(proc.pid, 9)  # the launcher's group gone; the setsid writer is not
        proc.wait()
        time.sleep(0.3)
        assert writable.populated(d) is True
        assert writable.quiesce(d)
        size = out.stat().st_size
        time.sleep(0.3)
        assert out.stat().st_size == size
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)
            proc.wait()


# ---------------------------------------------------------------- review t-42a795 (#375)

class Crash(Exception):
    pass


def test_a_scope_a_dead_worker_left_is_emptied_before_the_workspace_is_used(wc, monkeypatch):
    """codex-2: a scope is recorded before its launch and forgotten only once seen empty."""
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    t, job = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert bus.scopes(t["id"]) == []  # seen empty: forgotten
    bus.add_scope("agent-bus-j-dead-0001", t["id"], job["id"])  # a worker that died mid-turn
    bus.set_scope_cgroup("agent-bus-j-dead-0001", "/sys/fs/cgroup/fake/agent-bus-j-dead-0001.scope")
    wc["scopes"].quiet = False
    changes.revise(bus, wc["conf"], t["id"], "again")
    n = len(codex_calls(wc["env"]))
    run_job(bus, t["id"], code=1)
    assert len(codex_calls(wc["env"])) == n and bus.thread(t["id"])["status"] == "needs_human"
    assert "processes of an earlier turn still run" in bus.history(t["id"])["messages"][-1]["body"]
    assert bus.jobs(t["id"])[-1]["error"].startswith("not run: WORKSPACE_REFUSED")
    # Nor is it removed meanwhile, cancelled or not.
    from agent_bus.service import Service
    assert not writable.remove_workspace(bus, t["id"], wait=0) and bus.workspace(t["id"]) is not None
    wc["scopes"].quiet = True
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    assert bus.scopes(t["id"]) == [] and len(proposals(bus, t["id"])) == 2
    Service(bus, HUMAN).cancel(t["id"])
    assert writable.remove_workspace(bus, t["id"], wait=0) and bus.workspace(t["id"]) is None


def test_a_scope_that_wont_empty_keeps_its_record_and_blocks_the_next_revision(wc, monkeypatch):
    bus = wc["bus"]
    wc["scopes"].quiet = False
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    assert bus.thread(t["id"])["status"] == "needs_human" and len(bus.scopes(t["id"])) == 1
    changes.revise(bus, wc["conf"], t["id"], "again")  # accepted, but nothing runs while it is populated
    n = len(codex_calls(wc["env"]))
    run_job(bus, t["id"], code=1)
    assert len(codex_calls(wc["env"])) == n and not bus.publications(t["id"])


def test_no_run_starts_after_one_whose_scope_didnt_empty(wc):
    """codex-2: the resume fallback can't launch a second CLI once a scope didn't empty."""
    ad = adapter("codex", wc["conf"], repo=str(wc["repo"]))
    res = changes.contained_run(ad, str(wc["root"]), "p", 30, lambda *a: None, tag="j-1", path=None,
                                unquiet=["/sys/fs/cgroup/fake/agent-bus-j-1-x.scope"])
    assert res.refused and not res.launched and not res.ok
    res = changes.contained_run(ad, str(wc["root"]), "p", 30, lambda *a: None, tag="j-1", path=None, unquiet=[],
                                precheck=lambda: "WORKSPACE_REFUSED: .codex/config.toml: added")
    assert res.refused and not res.launched and res.error.startswith("WORKSPACE_REFUSED")
    assert not wc["env"]["log"].exists()  # codex-7: the CLI never ran


@pytest.mark.parametrize("at", ["capture", "inputs", "ref", "ref_written"])
def test_a_publication_a_dead_worker_left_is_finished_before_the_next_turn(wc, monkeypatch, at):
    """codex-3: recovered by its own job, before any turn may change the workspace."""
    bus, repo = wc["bus"], wc["repo"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    real_build = writable.build_commit
    if at == "capture":
        monkeypatch.setattr(writable, "build_commit", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    else:
        monkeypatch.setattr(writable, "_checkpoint", lambda stage: (_ for _ in ()).throw(Crash()) if stage == at else 0)
    t, job = changes.start(bus, wc["conf"], str(repo), wc["base"], "codex", "x")
    with pytest.raises(Crash):
        Worker(bus, job["id"]).run()
    monkeypatch.setattr(writable, "_checkpoint", lambda stage: None)
    monkeypatch.setattr(writable, "build_commit", real_build)
    assert bus.jobs(t["id"])[-1]["status"] == "failed" and not proposals(bus, t["id"])
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    p1, p2 = [p["data"] for p in proposals(bus, t["id"])]
    assert (p1["n"], p1["job_id"], p2["n"]) == (1, job["id"], 2)
    assert show(repo, p1["commit"], "notes.txt") == "first"  # the first turn's work, not the second's
    assert show(repo, p2["commit"], "notes.txt") == "first\nsecond"
    assert p1["partial"] is (at == "capture")  # a capture made after the turn's job died lost its reply
    assert len(codex_calls(wc["env"])) == 2


def test_a_reclaimed_job_finishes_its_publication_and_runs_no_second_turn(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    monkeypatch.setattr(writable, "_checkpoint", lambda stage: (_ for _ in ()).throw(Crash()) if stage == "ref" else 0)
    t, job = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    with pytest.raises(Crash):
        Worker(bus, job["id"]).run()
    monkeypatch.setattr(writable, "_checkpoint", lambda stage: None)
    with bus.tx():
        bus.conn.execute("UPDATE jobs SET status='queued', lease_owner=NULL, lease_expires=NULL, error=NULL WHERE id=?",
                         (job["id"],))
    run_job(bus, t["id"])
    assert len(codex_calls(wc["env"])) == 1 and len(proposals(bus, t["id"])) == 1
    assert bus.jobs(t["id"])[-1]["status"] == "done"


def test_a_cancel_after_the_intent_still_publishes_when_the_worker_died(wc, monkeypatch):
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    monkeypatch.setattr(writable, "_checkpoint", lambda stage: (_ for _ in ()).throw(Crash()) if stage == "inputs" else 0)
    t, job = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    with pytest.raises(Crash):
        Worker(bus, job["id"]).run()
    monkeypatch.setattr(writable, "_checkpoint", lambda stage: None)
    from agent_bus.service import Service
    Service(bus, HUMAN).cancel(t["id"])
    writable.sweep_workspaces(bus)  # the closed thread's workspace goes, its publication first
    [p] = proposals(bus, t["id"])
    assert p["data"]["n"] == 1 and bus.workspace(t["id"]) is None
    assert show(wc["repo"], p["data"]["commit"], "notes.txt") == "first"


def test_a_workspace_under_an_earlier_root_stays_masked_and_isnt_reused(wc, env, tmp_path, monkeypatch):
    """codex-4."""
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    tdir = bus.workspace(t["id"])["tdir"]
    new_root = tmp_path / "newroot"
    new_root.mkdir()
    conf = set_conf(env, writable_root=str(new_root))
    monkeypatch.setattr(writable, "check_root", lambda conf, checkout=None: os.path.realpath(new_root))
    masked = credential_paths()
    assert os.path.realpath(new_root) in masked and os.path.realpath(tdir) in masked
    conf = set_conf(env, writable_root=None)
    assert os.path.realpath(tdir) in credential_paths()  # cleared: still masked while it exists
    conf = set_conf(env, writable_root=str(new_root))
    changes.revise(bus, conf, t["id"], "again")
    n = len(codex_calls(wc["env"]))
    run_job(bus, t["id"], code=1)
    assert len(codex_calls(wc["env"])) == n
    assert "isn't under writable_root as configured now" in bus.history(t["id"])["messages"][-1]["body"]


def test_a_waiver_never_admits_a_writable_launch(wc, env, gated, monkeypatch):
    """codex-5."""
    from conftest import pass_isolation
    monkeypatch.setattr(isolation, "_containment", lambda bus: {"contained": True, "file_cap": 1})
    set_conf(env, participants={"codex": {"isolation_waiver": ["write", "mcp"]}})
    conf = cfg.Config.load()
    bus, repo = wc["bus"], str(wc["repo"])
    pass_isolation(wc["env"], mode="read-only", repo=repo)  # its sign-in, ruling out a cloud config
    ad = adapter("codex", conf, repo=repo)
    path = ad.commands_path([])
    gc = isolation.gate(bus, conf, ad, "commands", repo, repo, path); assert gc["ok"], gc  # waived, as before
    g = isolation.gate(bus, conf, ad, "writable", repo, repo, path)
    assert not g["ok"] and g["waived"] == [] and g["error"].startswith("ISOLATION_UNVERIFIED")
    pass_isolation(wc["env"], mode="writable", repo=repo, mcp="inconclusive")
    g = isolation.gate(bus, conf, ad, "writable", repo, repo, path)
    assert not g["ok"] and "inconclusive" in g["error"]


def test_the_gate_fingerprints_the_launcher_the_turn_is_started_with():
    """codex-6."""
    if writable.systemd_run() is None or writable._unshare() is None or writable.cgroup_problems():
        pytest.skip("no scopes here")
    from agent_bus.db import Bus
    desc = isolation._containment(Bus())
    argv = writable.contained_command("agent-bus-j-1", ["true"])
    assert desc["systemd-run"]["real"] == argv[0] and desc["unshare"]["real"] == argv[argv.index("--") + 1]


def test_a_revision_racing_a_cancel_leaves_no_job(wc, monkeypatch):
    """codex-8."""
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    jobs = len(bus.jobs(t["id"]))
    monkeypatch.setattr(bus, "transition", lambda *a, **k: False)  # a cancel won in between
    with pytest.raises(BusError) as e:
        changes.revise(bus, wc["conf"], t["id"], "again")
    assert e.value.code == "THREAD_CLOSED" and len(bus.jobs(t["id"])) == jobs


def test_a_busy_workspace_lock_refuses_without_using_a_revision(wc, monkeypatch):
    """codex-9."""
    from contextlib import contextmanager
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])

    @contextmanager
    def busy(tid, wait=0):
        yield False
    real = writable.ws_lock
    monkeypatch.setattr(writable, "ws_lock", busy)
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"], code=1)
    assert "ask for the revision again" in bus.history(t["id"])["messages"][-1]["body"]
    assert "agent-bus resume" not in bus.history(t["id"])["messages"][-1]["body"]
    assert changes.counted_jobs(bus, t["id"]) == 1
    monkeypatch.setattr(writable, "ws_lock", real)
    changes.revise(bus, wc["conf"], t["id"], "again")
    run_job(bus, t["id"])
    assert len(proposals(bus, t["id"])) == 2


@pytest.mark.skipif(not _scopes_here(), reason="no systemd user scopes on this host")
def test_a_detached_process_holding_the_clis_stdout_is_ended_with_the_scope(wc, monkeypatch):
    """codex-1, with real scopes: the CLI exits, a process it started in a session of its own keeps
    its stdout open; the scope is emptied as the turn ends, so the read sees EOF."""
    for name in ("cgroup_problems", "contained_command", "scope_dir", "contained", "populated", "quiesce"):
        monkeypatch.setattr(writable, name, REAL[name])  # the real ones, not FakeScopes'
    bus = wc["bus"]
    marker = f"sleep 300.{os.getpid()}{time.time_ns() % 100000}"
    monkeypatch.setenv("FAKE_CODEX_EDIT", f"echo first > notes.txt; setsid {marker} &")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x", timeout_s=120)
    started = time.time()
    done = threading.Event()
    threading.Thread(target=lambda: (run_job(bus, t["id"]), done.set()), daemon=True).start()
    try:
        assert done.wait(90), "the turn's read never ended"
    finally:
        kill_matching(marker)
    assert time.time() - started < 90 and len(proposals(bus, t["id"])) == 1
    assert bus.scopes(t["id"]) == []
    assert not matching(marker)


REAL = {name: getattr(writable, name) for name in
        ("cgroup_problems", "contained_command", "scope_dir", "contained", "populated", "quiesce")}


# ---------------------------------------------------------------- review t-42a795, pass 2

def test_the_launch_fence_runs_the_cli_only_on_go(tmp_path):
    """codex-2: a launcher whose worker died (the pipe closed without "go") never runs the CLI."""
    for word, ran in ((b"go\n", True), (b"", False), (b"no\n", False)):
        r, w = os.pipe()
        out = tmp_path / "ran"
        proc = subprocess.Popen(writable.fence_command(r, ["sh", "-c", f"echo yes > {out}"]), pass_fds=(r,))
        os.close(r)
        if word:
            os.write(w, word)
        os.close(w)
        assert proc.wait(30) == (0 if ran else 97) and out.exists() is ran
        out.unlink(missing_ok=True)


def test_a_scope_that_wont_empty_doesnt_hold_the_read_open(wc, monkeypatch):
    """codex-1: a detached process holds the CLI's stdout and its scope won't empty: the read
    stops anyway, nothing is captured, the scope's record stays."""
    bus = wc["bus"]
    wc["scopes"].quiet = False
    marker = f"sleep 301.{os.getpid()}{time.time_ns() % 100000}"
    monkeypatch.setenv("FAKE_CODEX_EDIT", f"echo first > notes.txt; setsid {marker} &")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    done = threading.Event()
    threading.Thread(target=lambda: (run_job(bus, t["id"]), done.set()), daemon=True).start()
    try:
        assert done.wait(60), "the turn's read never ended"
    finally:
        kill_matching(marker)
    assert bus.thread(t["id"])["status"] == "needs_human" and not bus.publications(t["id"])
    assert len(bus.scopes(t["id"])) == 1


def test_removal_keeps_a_workspace_whose_publication_couldnt_be_finished(wc, monkeypatch):
    """codex-3: the only copy of an unpublished turn's work isn't deleted."""
    bus = wc["bus"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    monkeypatch.setattr(writable, "build_commit", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    t, job = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    with pytest.raises(Crash):
        Worker(bus, job["id"]).run()
    from agent_bus.service import Service
    Service(bus, HUMAN).cancel(t["id"])

    def failing(*a, **k):
        raise BusError("COMMIT_FAILED", "git commit-tree failed")
    monkeypatch.setattr(writable, "build_commit", failing)
    writable.sweep_workspaces(bus)
    assert bus.workspace(t["id"]) is not None and bus.publication(job["id"])["state"] == "intent"
    monkeypatch.undo()
    writable.sweep_workspaces(bus)
    assert bus.workspace(t["id"]) is None and len(proposals(bus, t["id"])) == 1


def test_prune_refuses_an_uncaptured_intent_before_its_scan(wc, monkeypatch):
    """codex-10: removing the workspace after the scan can't create a ref prune missed."""
    bus, repo = wc["bus"], wc["repo"]
    monkeypatch.setenv("FAKE_CODEX_EDIT", EDIT)
    monkeypatch.setattr(writable, "build_commit", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    t, job = changes.start(bus, wc["conf"], str(repo), wc["base"], "codex", "x")
    with pytest.raises(Crash):
        Worker(bus, job["id"]).run()
    monkeypatch.undo()
    from agent_bus.service import Service
    Service(bus, HUMAN).cancel(t["id"])
    out = writable.prune(bus)
    assert out["removed_workspaces"] == [t["id"]] and not git(repo, "for-each-ref", "refs/agent-bus/")
    assert bus.publication(job["id"])["state"] == "refused" and not proposals(bus, t["id"])


def test_a_recorded_workspace_needs_a_head_build_that_masks_it(wc, env):
    """codex-4: with writable_root and peer_writes gone from the config, a recorded workspace still
    asks a self-hosted review's head build for the "writable" feature."""
    bus = wc["bus"]
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x")
    run_job(bus, t["id"])
    conf = set_conf(env, writable_root=None, repos=[{"path": str(wc["repo"]), "peer_commands": True}])
    assert not conf.uses_peer_writes()
    w = Worker(bus, bus.jobs(t["id"])[-1]["id"])
    assert w.needs_writable_build()
    from agent_bus.service import Service
    Service(bus, HUMAN).cancel(t["id"])
    writable.sweep_workspaces(bus)
    assert not Worker(bus, bus.jobs(t["id"])[-1]["id"]).needs_writable_build()


# ---------------------------------------------------------------- review t-42a795, pass 3

def test_a_cli_that_outlives_its_kill_doesnt_hold_the_worker(wc, monkeypatch):
    """codex-1: the CLI itself survives the kill (as in uninterruptible I/O) and its scope won't
    empty: the turn still ends at its limit, parks and keeps the scope's record."""
    bus = wc["bus"]
    wc["scopes"].quiet = False
    monkeypatch.setattr(peers, "_killpg", lambda proc: None)  # nothing it does ends the CLI
    monkeypatch.setenv("FAKE_CODEX_SLEEP", "150")
    t, _ = changes.start(bus, wc["conf"], str(wc["repo"]), wc["base"], "codex", "x", timeout_s=30)
    done = threading.Event()
    threading.Thread(target=lambda: (run_job(bus, t["id"]), done.set()), daemon=True).start()
    try:
        assert done.wait(75), "the worker waited for a CLI that never exits"
    finally:
        kill_matching(os.path.realpath(wc["root"]))
    assert bus.thread(t["id"])["status"] == "needs_human" and not bus.publications(t["id"])
    assert len(bus.scopes(t["id"])) == 1


def test_a_launch_that_fails_closes_each_fence_end_once(wc, monkeypatch):
    """codex-11: the launch error is the one reported, and no descriptor is closed twice."""
    closed: list[int] = []
    fence: list[int] = []
    real_close, real_pipe = os.close, os.pipe

    def close(fd):
        closed.append(fd)
        real_close(fd)

    def pipe():
        fence[:] = [*real_pipe(), len(closed)]  # the last pipe made, and the closes before it
        return tuple(fence[:2])
    real_popen = subprocess.Popen

    def popen(*a, **kw):
        if kw.get("pass_fds"):  # the fenced launch only
            raise FileNotFoundError(2, "No such file or directory", "systemd-run")
        return real_popen(*a, **kw)
    ad = adapter("codex", wc["conf"], repo=str(wc["repo"]))
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(os, "pipe", pipe)
    monkeypatch.setattr(os, "close", close)
    res = changes.contained_run(ad, str(wc["root"]), "p", 30, lambda *a: None, tag="j-1", path=None, unquiet=[])
    monkeypatch.setattr(os, "close", real_close)
    monkeypatch.setattr(os, "pipe", real_pipe)
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    assert res.error.startswith("could not start") and not res.launched
    r, w, before = fence  # the fence's: the last pipe made before the launch
    after = closed[before:]
    assert after.count(r) == 1 and after.count(w) == 1
