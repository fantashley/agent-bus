"""#445: what a reviewer leaves in .agent-bus-keep/ in its writable copy comes back in its next pass
of the same review, to it alone, and goes when the review is closed (keep.py, t-4a3c70)."""
import os
import subprocess

import pytest

from agent_bus import keep, prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.peers import TurnResult
from agent_bus.service import Service
from agent_bus.worker import Worker, _group_gone

from test_peer_commands import opt_in, run_review
from test_read_repos import calls
from test_review_rounds import git_repo


@pytest.fixture(autouse=True)
def confined(monkeypatch):
    monkeypatch.setattr(keep, "CONFINED", True)  # as on Linux


@pytest.fixture
def copy(env):
    d = env["tmp"] / "copy"
    d.mkdir()
    keep.make(str(d), keep.Kept())
    return d


def save(copy, thread, agent, head):
    keep.put(thread, agent, keep.Kept(keep.take(str(copy)), head))


def again(env, thread="t-1", agent="codex"):
    """A next copy's directory, as {path: text}."""
    d = env["tmp"] / os.urandom(4).hex()
    d.mkdir()
    keep.make(str(d), keep.load(thread, agent))
    top = d / keep.NAME
    return {str(p.relative_to(top)): p.read_text() for p in top.rglob("*") if p.is_file()}


def test_files_come_back_to_the_same_reviewer_of_the_same_thread_only(env, copy):
    d = copy / keep.NAME
    (d / "sub").mkdir()
    (d / "sub" / "r.py").write_text("print(1)\n")
    (d / "run.sh").write_text("#!/bin/sh\n")
    (d / "run.sh").chmod(0o755)
    save(copy, "t-1", "codex", "h1")
    assert again(env) == {"sub/r.py": "print(1)\n", "run.sh": "#!/bin/sh\n"}
    assert again(env, agent="claude") == {} == again(env, thread="t-2")
    got = keep.load("t-1", "codex")
    assert got.head == "h1" and {p: x for p, (x, _) in got.files.items()} == {"sub/r.py": False, "run.sh": True}
    assert len(list((keep.top() / "t-1").iterdir())) == 1
    (d / "run.sh").unlink()  # removed by the reviewer: gone next time
    save(copy, "t-1", "codex", "h2")
    assert list(again(env)) == ["sub/r.py"]


def test_links_and_special_files_are_never_followed_or_kept(env, copy):
    d, secret = copy / keep.NAME, env["tmp"] / "secret"
    secret.mkdir()
    (secret / "s.txt").write_text("s3cret")
    (d / "f").symlink_to(secret / "s.txt")
    (d / "dir").symlink_to(secret)
    os.mkfifo(d / "pipe")
    (d / "ok").write_text("ok")
    assert list(keep.take(str(copy))) == ["ok"]
    (d / "ok").unlink()
    for n in ("f", "dir", "pipe"):
        (d / n).unlink()
    d.rmdir()
    d.symlink_to(secret)  # the directory itself
    with pytest.raises(OSError):
        keep.take(str(copy))


@pytest.mark.parametrize("fill, why", [
    (lambda d: [(d / str(i)).write_text("x") for i in range(keep.MAX_FILES + 1)], "over 64 files or directories"),
    (lambda d: [(d / str(i)).mkdir() for i in range(keep.MAX_FILES + 1)], "over 64 files or directories"),
    (lambda d: (d / "big").write_bytes(b"x" * (keep.MAX_BYTES + 1)), "over 1 MiB"),
])
def test_over_the_caps_the_earlier_files_stay_and_the_reason_is_kept(env, copy, worker, fill, why):
    d = copy / keep.NAME
    (d / "ok").write_text("ok")
    worker.keep_files(str(copy), "codex", "h1", [])
    fill(d)
    worker.keep_files(str(copy), "codex", "h2", [])
    got = keep.load(worker.thread_id, "codex")
    assert again(env, worker.thread_id) == {"ok": "ok"} and (got.head, got.why) == ("h1", why)


@pytest.fixture
def worker(env, no_spawn):
    """A worker that holds its job on an open review."""
    opt_in(env)
    bus = env["bus"]
    base, commit = git_repo(env["repo"])
    tid = Service(bus, HUMAN).request_review("codex", str(env["repo"]), base, commit("one\n"))["thread"]["id"]
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    assert bus.claim_job(w.job["id"], w.owner, os.getpid())
    return w


def test_a_worker_that_lost_its_lease_stores_nothing(env, copy, worker):
    (copy / keep.NAME / "ok").write_text("ok")
    worker.bus.conn.execute("UPDATE jobs SET lease_owner='another' WHERE id=?", (worker.job["id"],))
    worker.keep_files(str(copy), "codex", "h1", [])
    assert keep.load(worker.thread_id, "codex") == keep.Kept()


def test_nothing_is_taken_while_a_process_of_the_turn_runs(env, copy, worker, monkeypatch):
    monkeypatch.setattr("agent_bus.worker._group_gone", lambda pid: False)
    (copy / keep.NAME / "ok").write_text("ok")
    worker.keep_files(str(copy), "codex", "h1", [1])
    assert keep.load(worker.thread_id, "codex") == keep.Kept(why="a process of that turn was still running")


def test_commands_that_couldnt_be_stopped_are_a_reason_too(env, copy, worker):
    worker.keep_files(str(copy), "codex", "h1", [], stopped=False)
    assert keep.load(worker.thread_id, "codex").why == "a process of that turn was still running"


def test_a_turn_that_changed_nothing_keeps_the_head_and_an_unseen_reason(env, copy, worker):
    # A resume that failed at once, or a repair turn (antigravity-1 on PR #457).
    tid, d = worker.thread_id, copy / keep.NAME
    (d / "ok").write_text("ok")
    worker.keep_files(str(copy), "codex", "h1", [])
    had = keep.load(tid, "codex")
    had.why = "over 1 MiB"
    keep.put(tid, "codex", had)
    worker.keep_files(str(copy), "codex", "h2", [], seen=False)
    assert keep.load(tid, "codex") == had
    worker.keep_files(str(copy), "codex", "h2", [], seen=True)
    assert keep.load(tid, "codex") == keep.Kept(had.files, "h1")


def test_a_fresh_session_after_a_failed_resume_still_sees_the_reason(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    data = {"ok": (False, "b2s=")}
    keep.put(tid, "codex", keep.Kept(data, h1, "over 1 MiB"))
    run_cli, prompts_run = Worker.run_cli, []

    def failing(self, ad, commands, snap, prompt, *a, **kw):
        if kw.get("resume_id"):
            run = ad.run
            monkeypatch.setattr(ad, "run", lambda p, *b, **k: (run(p, *b, **k), prompts_run.append(p), TurnResult(
                ok=False, error="no such session"))[2])
            try:
                return run_cli(self, ad, commands, snap, prompt, *a, **kw)
            finally:
                monkeypatch.setattr(ad, "run", run)
        return run_cli(self, ad, commands, snap, prompt, *a, **kw)
    monkeypatch.setattr(Worker, "run_cli", failing)
    Service(bus, HUMAN).request_review("codex", str(repo), base, commit("two\n"), prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    end = (prompts.KEEP_HAS.format(name=keep.NAME, n=1, head=h1[:12])
           + prompts.KEEP_NOT.format(name=keep.NAME, why="over 1 MiB"))
    assert len(prompts_run) == 1 and prompts_run[0].endswith(end) and calls(env)[-1]["prompt"].endswith(end)
    assert calls(env)[-1]["prompt"] != prompts_run[0]
    assert keep.load(tid, "codex") == keep.Kept(data, h1)  # seen now


def test_a_store_that_cant_be_read_isnt_taken_for_an_empty_one(env, copy, worker, monkeypatch):
    (copy / keep.NAME / "ok").write_text("ok")
    worker.keep_files(str(copy), "codex", "h1", [])
    had = keep.load(worker.thread_id, "codex")

    def fail(*a):
        raise OSError(5, "Input/output error")
    with monkeypatch.context() as m:
        m.setattr(keep, "load", fail)
        worker.keep_files(str(copy), "codex", "h2", [])
    assert keep.load(worker.thread_id, "codex") == had


def test_a_directory_that_couldnt_be_made_whole_isnt_left(env):
    d = env["tmp"] / "c"
    d.mkdir()
    with pytest.raises(OSError):
        keep.make(str(d), keep.Kept({"a": (False, ""), "a/b": (False, "")}))
    assert not (d / keep.NAME).exists()


def test_a_process_group_is_gone_once_its_last_member_is():
    p = subprocess.Popen(["sh", "-c", "sleep 60 & wait"], start_new_session=True)
    assert not _group_gone(p.pid, 0.1)
    os.killpg(p.pid, 9)
    p.wait()
    assert _group_gone(p.pid)


def test_a_failed_store_leaves_the_earlier_files(env, copy, monkeypatch):
    (copy / keep.NAME / "ok").write_text("ok")
    save(copy, "t-1", "codex", "h1")

    def fail(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        save(copy, "t-1", "codex", "h2")
    assert keep.load("t-1", "codex").head == "h1" and len(list((keep.top() / "t-1").iterdir())) == 1


@pytest.mark.parametrize("close", ["finish_review", "cancel"])
def test_closing_an_idle_review_removes_them_at_once(env, copy, worker, close):
    tid, bus = worker.thread_id, worker.bus
    (copy / keep.NAME / "ok").write_text("ok")
    worker.keep_files(str(copy), "codex", "h1", [])
    keep.sweep(bus)
    assert again(env, tid) == {"ok": "ok"}  # still open
    bus.finish_job(worker.job["id"], "done", worker.owner)
    getattr(Service(bus, HUMAN), close)(tid, *(["enough"] if close == "finish_review" else []))
    assert not (keep.top() / tid).exists()


def test_a_reviewer_gets_its_script_again_and_it_goes_with_the_review(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    seen = []
    orig = Worker.keep_files

    def keep_files(self, copy, agent, head, pids, *rest):  # what the turn's commands would leave
        script = os.path.join(copy, keep.NAME, "repro.py")
        seen.append(os.path.exists(script))
        with open(script, "a") as f:
            f.write("print(1)\n")
        assert pids
        orig(self, copy, agent, head, pids, *rest)
    monkeypatch.setattr(Worker, "keep_files", keep_files)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    say = lambda text: text.format(name=keep.NAME, files=64, size=1)  # noqa: E731
    first = calls(env)[-1]
    assert say(prompts.COMMANDS_KEEP) in first["prompt"] and "files you left there" not in first["prompt"]
    assert not os.path.exists(first["cwd"]) and bus.thread(tid)["status"] == "open"
    assert (keep.top() / tid).is_dir()
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert seen == [False, True]
    prompt = calls(env)[-1]["prompt"]
    assert say(prompts.COMMANDS_KEEP_BRIEF) in prompt
    assert prompt.endswith(prompts.KEEP_HAS.format(name=keep.NAME, n=1, head=h1[:12]))
    assert bus.thread(tid)["status"] == "resolved" and not (keep.top() / tid).exists()


def test_a_turn_whose_files_couldnt_be_copied_is_told(env, no_spawn, monkeypatch):
    opt_in(env)

    def fail(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(keep, "make", fail)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert by["codex"]["prompt"].endswith(prompts.KEEP_FAILED.format(name=keep.NAME, why="No space left on device"))


def test_a_head_with_that_name_isnt_touched(env):
    head = env["tmp"] / "h"
    head.mkdir()
    (head / keep.NAME).write_text("the head's\n")
    assert not keep.offered(str(head)) and keep.offered(str(env["tmp"]))
    keep.CONFINED = False  # macOS (the fixture puts it back)
    assert not keep.offered(str(env["tmp"]))
    w = Worker.__new__(Worker)
    assert w.commands_keep(snapshot.Snapshot(head="h", path=str(head))) == ""


def test_a_read_only_reviewer_has_none(env, no_spawn, monkeypatch):
    opt_in(env)
    _, by = run_review(env, monkeypatch)
    assert keep.NAME in by["codex"]["prompt"] and keep.NAME not in by["claude"]["prompt"]
