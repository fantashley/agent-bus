"""#445: what a reviewer leaves in .agent-bus-keep/ in its writable copy comes back in its next pass
of the same review, to it alone, and goes when the review is closed (keep.py, t-4a3c70)."""
import os

import pytest

from agent_bus import keep, prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_peer_commands import opt_in, run_review
from test_read_repos import calls
from test_review_rounds import git_repo


@pytest.fixture
def copy(env):
    d = env["tmp"] / "copy"
    d.mkdir()
    keep.restore(str(d), "t-1", "codex")
    return d


def again(env, thread="t-1", agent="codex"):
    """A next copy's directory, as {path: text}."""
    d = env["tmp"] / os.urandom(4).hex()
    d.mkdir()
    keep.restore(str(d), thread, agent)
    top = d / keep.NAME
    return {str(p.relative_to(top)): p.read_text() for p in top.rglob("*") if p.is_file()}


def test_files_come_back_to_the_same_reviewer_of_the_same_thread_only(env, copy):
    d = copy / keep.NAME
    (d / "sub").mkdir()
    (d / "sub" / "r.py").write_text("print(1)\n")
    (d / "run.sh").write_text("#!/bin/sh\n")
    (d / "run.sh").chmod(0o755)
    assert keep.save(str(copy), "t-1", "codex", "h1") == 2
    assert again(env) == {"sub/r.py": "print(1)\n", "run.sh": "#!/bin/sh\n"}
    assert again(env, agent="claude") == {} == again(env, thread="t-2")
    assert keep.kept("t-1", "codex") == keep.Kept(2, "h1")
    (d / "run.sh").unlink()  # removed by the reviewer: gone next time
    assert keep.save(str(copy), "t-1", "codex", "h2") == 1 and list(again(env)) == ["sub/r.py"]


def test_links_and_special_files_are_never_followed_or_kept(env, copy):
    d, secret = copy / keep.NAME, env["tmp"] / "secret"
    secret.mkdir()
    (secret / "s.txt").write_text("s3cret")
    (d / "f").symlink_to(secret / "s.txt")
    (d / "dir").symlink_to(secret)
    os.mkfifo(d / "pipe")
    (d / "ok").write_text("ok")
    assert keep.save(str(copy), "t-1", "codex", "h1") == 1 and again(env) == {"ok": "ok"}
    (d / "ok").unlink()
    for n in ("f", "dir", "pipe"):
        (d / n).unlink()
    d.rmdir()
    d.symlink_to(secret)  # the directory itself
    with pytest.raises(OSError):
        keep.save(str(copy), "t-1", "codex", "h2")
    assert again(env) == {"ok": "ok"}


@pytest.mark.parametrize("fill, why", [
    (lambda d: [(d / str(i)).write_text("x") for i in range(keep.MAX_FILES + 1)], "over 64 files or directories"),
    (lambda d: [(d / str(i)).mkdir() for i in range(keep.MAX_FILES + 1)], "over 64 files or directories"),
    (lambda d: (d / "big").write_bytes(b"x" * (keep.MAX_BYTES + 1)), "over 1 MiB"),
])
def test_over_the_caps_the_earlier_files_stay_and_the_reason_is_kept(env, copy, fill, why):
    d = copy / keep.NAME
    (d / "ok").write_text("ok")
    keep.save(str(copy), "t-1", "codex", "h1")
    fill(d)
    with pytest.raises(keep.NotKept, match=why):
        keep.save(str(copy), "t-1", "codex", "h2")
    assert again(env) == {"ok": "ok"} and keep.kept("t-1", "codex") == keep.Kept(1, "h1", why)


def test_a_reviewer_gets_its_script_again_and_it_goes_with_the_review(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    seen = []
    orig = Worker.keep_files

    def keep_files(self, copy, agent, head):  # what the turn's commands would leave
        script = os.path.join(copy, keep.NAME, "repro.py")
        seen.append(os.path.exists(script))
        with open(script, "a") as f:
            f.write("print(1)\n")
        orig(self, copy, agent, head)
    monkeypatch.setattr(Worker, "keep_files", keep_files)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    say = lambda text: text.format(name=keep.NAME, files=64, size=1)  # noqa: E731
    first = calls(env)[-1]
    assert say(prompts.COMMANDS_KEEP) in first["prompt"] and "It has" not in first["prompt"]
    assert not os.path.exists(first["cwd"]) and bus.thread(tid)["status"] == "open"
    assert (keep.top() / tid).is_dir()
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert seen == [False, True]
    assert say(prompts.COMMANDS_KEEP_BRIEF) + prompts.KEEP_HAS.format(n=1, head=h1[:12]) in calls(env)[-1]["prompt"]
    assert bus.thread(tid)["status"] == "resolved" and not (keep.top() / tid).exists()


def test_a_turn_whose_files_couldnt_be_copied_is_told(env, no_spawn, monkeypatch):
    opt_in(env)

    def fail(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(keep, "restore", fail)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert by["codex"]["prompt"].endswith(prompts.KEEP_FAILED.format(name=keep.NAME, why="No space left on device"))
    assert not keep.top().exists() or not list(keep.top().rglob("why"))


def test_files_without_their_label_arent_given(env, copy):
    (copy / keep.NAME / "ok").write_text("ok")
    keep.save(str(copy), "t-1", "codex", "h1")
    next(keep.top().rglob("head")).unlink()  # stopped halfway through a save
    assert again(env) == {} and keep.kept("t-1", "codex") == keep.Kept()


def test_a_head_with_that_name_isnt_touched(env):
    head = env["tmp"] / "h"
    head.mkdir()
    (head / keep.NAME).write_text("the head's\n")
    assert not keep.offered(str(head)) and keep.offered(str(env["tmp"]))
    w = Worker.__new__(Worker)
    assert w.commands_keep("codex", snapshot.Snapshot(head="h", path=str(head))) == ""


def test_a_read_only_reviewer_has_none(env, no_spawn, monkeypatch):
    opt_in(env)
    _, by = run_review(env, monkeypatch)
    assert keep.NAME in by["codex"]["prompt"] and keep.NAME not in by["claude"]["prompt"]
