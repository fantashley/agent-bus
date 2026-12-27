"""#17: a Codex reviewer may run commands in a review with read repos or upstream source files.
Their copies are made in agent-bus's state, which a command turn can't read, so a job whose
reviewers may run commands copies them into a read slot beside the state; each command turn's
profile masks every other slot (design t-a588ce)."""
import os

from agent_bus import config as cfg
from agent_bus import snapshot, upstream
from agent_bus.worker import Worker

from test_peer_commands import codex_argv, filesystem, flag_values, opt_in, run_review
from test_read_repos import library
from test_upstream_sources_300 import C1, HM, fake_fetch


def watch_turns(monkeypatch):
    """What each command turn's read slot holds while its CLI runs."""
    seen = []
    orig = Worker.run_cli

    def run_cli(self, ad, commands, snap, prompt, cwd, timeout, emit, **kw):
        if commands and self._slot is not None:
            files = sorted(os.path.relpath(os.path.join(d, f), self._slot.path)
                           for d, _, fs in os.walk(self._slot.path) for f in fs)
            seen.append({"slot": self._slot.path, "files": files, "prompt": prompt})
        return orig(self, ad, commands, snap, prompt, cwd, timeout, emit, **kw)

    monkeypatch.setattr(Worker, "run_cli", run_cli)
    return seen


def test_slots_are_taken_one_job_at_a_time_emptied_and_swept(env):
    src = env["tmp"] / "src"
    (src / "d").mkdir(parents=True)
    (src / "d" / "f.txt").write_text("hi")
    a = snapshot.take_slot()
    b = snapshot.take_slot()
    assert a.path != b.path and {a.path, b.path} <= set(snapshot.slot_paths())
    assert all(os.path.isdir(p) for p in snapshot.slot_paths())  # made up front, for the masks
    dest = snapshot.publish(a, "r0", str(src))
    assert open(os.path.join(dest, "d", "f.txt")).read() == "hi"
    assert not os.access(os.path.join(dest, "d"), os.W_OK)  # read-only
    assert os.listdir(a.path) == ["r0"]  # no staging left
    snapshot.sweep_slots()  # a held slot is left alone
    assert os.listdir(a.path) == ["r0"]
    snapshot.give_slot(a)
    assert os.path.isdir(a.path) and os.listdir(a.path) == []  # emptied, never removed
    # A crashed worker's slot: its lock went with it; the next sweep (or taker) empties it.
    c = snapshot.take_slot()
    snapshot.publish(c, "u", str(src))
    snapshot.release(c.fd)
    snapshot.sweep_slots()
    assert os.listdir(c.path) == []
    snapshot.give_slot(b)


def test_a_full_pool_returns_none(env, monkeypatch):
    monkeypatch.setattr(snapshot, "READ_SLOTS", 2)
    held = [snapshot.take_slot(), snapshot.take_slot()]
    assert snapshot.take_slot() is None
    snapshot.give_slot(held[0])
    assert snapshot.take_slot() is not None


def test_a_command_turn_masks_every_other_slot_or_all_of_them(env):
    copy = str(snapshot.work_root() / "t-x" / "copy")
    own = snapshot.slot_paths()[3]
    fs = filesystem(flag_values(codex_argv(env, {"copy": copy, "network": False, "slot": own}), "-c"))
    assert own not in fs  # read through ":root" = read, never written
    assert all(fs[p] == "none" for p in snapshot.slot_paths() if p != own)
    assert [k for k, v in fs.items() if v != "none"] == [":root", copy]
    fs = filesystem(flag_values(codex_argv(env, {"copy": copy, "network": False}), "-c"))
    assert fs[os.path.realpath(snapshot.slot_root())] == "none"


def test_a_review_with_read_repos_and_upstream_files_runs_commands_in_a_slot(env, no_spawn, monkeypatch):
    lib, first, _ = library(env)
    opt_in(env, str(lib))
    monkeypatch.setattr(upstream, "fetch", fake_fetch({upstream.url(upstream.parse([HM])[0]): b"{ }\n"}))
    seen = watch_turns(monkeypatch)
    tid, by = run_review(env, monkeypatch, read_repos=[str(lib)], upstream_sources=[HM])
    codex_call, claude = by["codex"], by["claude"]
    # Codex ran commands, in a writable copy of the head.
    assert codex_call["cwd"].startswith(str(snapshot.work_root() / tid) + os.sep) and codex_call["cwd_writable"]
    [turn] = seen
    slot = turn["slot"]
    assert "r0/src/api.py" in turn["files"] and f"u/nix-community/home-manager/{C1}/modules/misc/nixpkgs.nix" \
        in turn["files"]
    # Both reviewers read the copies in the slot, not in agent-bus's state.
    for c in (codex_call, claude):
        assert f"read it at {slot}/r0 (3 files" in c["prompt"]
        assert f"read it at {slot}/u/nix-community/home-manager/{C1}/modules/misc/nixpkgs.nix" in c["prompt"]
        assert "/.read/" not in c["prompt"]
    fs = filesystem(flag_values(codex_call["argv"], "-c"))
    assert slot not in fs and all(fs[p] == "none" for p in snapshot.slot_paths() if p != slot)
    assert os.listdir(slot) == []  # given back, emptied, at the job's end
    assert any(e["text"] == f"read slot for the reviewers' commands: {slot}"
               for e in env["bus"].events(tid, kind="snapshot"))


def test_without_a_reviewer_that_runs_commands_no_slot_is_taken(env, no_spawn, monkeypatch):
    lib, _, _ = library(env)
    opt_in(env, str(lib))
    tid, by = run_review(env, monkeypatch, reviewers=("claude",), read_repos=[str(lib)])
    assert str(snapshot.root()) in by["claude"]["prompt"]  # the copy in the state, as before
    assert not any("read slot" in e["text"] for e in env["bus"].events(tid, kind="snapshot"))


def test_a_full_pool_keeps_the_review_read_only(env, no_spawn, monkeypatch):
    lib, _, _ = library(env)
    opt_in(env, str(lib))
    monkeypatch.setattr(snapshot, "READ_SLOTS", 1)
    other = snapshot.take_slot()
    try:
        tid, by = run_review(env, monkeypatch, reviewers=("codex",), read_repos=[str(lib)])
    finally:
        snapshot.give_slot(other)
    assert 'sandbox_mode="read-only"' in flag_values(by["codex"]["argv"], "-c")
    assert str(snapshot.root()) in by["codex"]["prompt"]
    assert any(e["text"].startswith("the reviewers can't run commands in this job: none of the 1 read slots is "
                                    "free") for e in env["bus"].events(tid, kind="snapshot"))


def test_a_read_repo_holding_a_masked_path_keeps_the_review_read_only(env, no_spawn, monkeypatch):
    # A tracked file at a credential path would become readable through its copy.
    lib, _, _ = library(env)
    opt_in(env, str(lib))
    monkeypatch.setenv("GH_CONFIG_DIR", str(lib / "src"))
    tid, by = run_review(env, monkeypatch, reviewers=("codex",), read_repos=[str(lib)])
    assert 'sandbox_mode="read-only"' in flag_values(by["codex"]["argv"], "-c")
    assert any("is in, or holds, a path commands can't read" in e["text"]
               for e in env["bus"].events(tid, kind="snapshot"))


def test_a_review_path_in_the_slots_is_left_out(env, no_spawn, monkeypatch):
    snapshot.make_slots()
    opt_in(env, review_path=[snapshot.slot_paths()[0]])
    tid, _ = run_review(env, monkeypatch, reviewers=("codex",))
    assert any("read slots" in e["text"] for e in env["bus"].events(tid, kind="review_path"))


def test_a_head_build_handoff_gives_the_slot_back(env):
    # run_head drops this worker's slot and its copies: the head's worker makes its own.
    w = Worker.__new__(Worker)
    w._slot = snapshot.take_slot()
    w._inputs = ([], None)
    path = w._slot.path
    w.drop_slot()
    assert w._slot is None and "_inputs" not in w.__dict__
    assert snapshot.take_slot().path == path  # free again
    assert cfg.state_dir().name + "-read" == snapshot.slot_root().name


def test_the_network_line_says_whether_a_loopback_test_can_run():
    # codex 0.175.0, live probe 2026-12-10: with network on, a server on the sandbox's own
    # 127.0.0.1 is reachable by a client that skips the proxy; with it off, no socket at all.
    # And (#353, codex exec 2026-12-12) one proxied request to it fails the whole command.
    from agent_bus import prompts
    on = " ".join(prompts.PEER_COMMANDS_NET.split())
    # Since #356 NO_PROXY is set for loopback, so only a client that ignores it fails the command.
    assert "A test's own server on 127.0.0.1 works: bash and zsh set NO_PROXY for loopback" in on
    # sh -c reads no startup file (codex-1 of t-a64ecf): the explicit form stays.
    # Both names: codex empties both, and urllib reads no_proxy first (codex-1 of t-a64ecf).
    assert "with sh, or if it is empty, start the command with both" in on
    assert "NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1" in on
    assert "ignores NO_PROXY fails the whole command and loses its output" in on
    assert "Unix sockets" in on
    brief = " ".join(prompts.PEER_COMMANDS_NET_BRIEF.split())
    assert "a test's own server on 127.0.0.1 works (with sh, start the command with both" in brief
    assert "NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1" in brief
    assert "ignores NO_PROXY fails the whole command" in brief
    assert "a test that starts its own server can't run here" in " ".join(prompts.PEER_COMMANDS_NO_NET.split())


def test_a_slot_that_cant_be_emptied_is_passed_over(env, monkeypatch):
    # codex-2: a leftover a new job's names wouldn't replace must never reach its reviewer.
    first = snapshot.take_slot()
    snapshot.release(first.fd)  # its worker died with the slot full
    monkeypatch.setattr(snapshot, "remove", lambda p: False)
    (open(os.path.join(first.path, "u"), "w")).write("left over")
    other = snapshot.take_slot()
    assert other.path != first.path and os.path.exists(os.path.join(first.path, "u"))
    snapshot.give_slot(other)


def test_a_symlinked_slot_is_never_emptied_or_used(env, tmp_path):
    # codex-3: emptying through a symlink would delete the target's files.
    snapshot.make_slots()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("mine")
    slot0 = snapshot.slot_paths()[0]
    os.rmdir(slot0)
    os.symlink(victim, slot0)
    snapshot.sweep_slots()
    got = snapshot.take_slot()
    assert got.path != slot0 and (victim / "keep.txt").read_text() == "mine"
    snapshot.give_slot(got)


def test_a_slot_holding_a_masked_path_is_passed_over(env, no_spawn, monkeypatch):
    # codex-5: its own turn's profile would mask it.
    lib, _, _ = library(env)
    opt_in(env, str(lib))
    snapshot.make_slots()
    monkeypatch.setenv("GH_CONFIG_DIR", snapshot.slot_paths()[0])
    seen = watch_turns(monkeypatch)
    run_review(env, monkeypatch, reviewers=("codex",), read_repos=[str(lib)])
    assert seen and seen[0]["slot"] == snapshot.slot_paths()[1]


def test_a_turns_cli_keeps_the_slot_after_its_worker_is_gone(env, no_spawn, monkeypatch):
    # codex-1: a CLI still running when its worker dies keeps the job's slot.  Recorded by pid in
    # the masked state, not by a descriptor its commands could unlock.
    import subprocess
    import sys
    lib, _, _ = library(env)
    opt_in(env, str(lib))
    seen = watch_turns(monkeypatch)
    run_review(env, monkeypatch, reviewers=("codex",), read_repos=[str(lib)])
    slot = seen[0]["slot"]
    k = snapshot.slot_paths().index(slot)
    pids = [int(line.split()[0]) for line in snapshot._procs(k).read_text().splitlines()]
    assert pids  # the fake CLI was recorded (it has exited since)
    held = snapshot.take_slot(lambda p: p == slot)  # it has exited, so the slot is free again
    assert held is not None
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        snapshot.note_process(held, child.pid)
        snapshot.release(held.fd)  # the worker is gone; its CLI isn't
        assert snapshot.take_slot(lambda p: p == slot) is None
        snapshot.sweep_slots()
    finally:
        child.kill()
        child.wait()
    assert snapshot.take_slot(lambda p: p == slot) is not None


def test_a_symlinked_pool_is_never_swept_or_used(env, tmp_path):
    # codex-3: the pool's own directory, not only each slot, must be agent-bus's.
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "0").mkdir(parents=True)
    (elsewhere / "0" / "keep.txt").write_text("mine")
    snapshot.slot_root().parent.mkdir(parents=True, exist_ok=True)
    os.symlink(elsewhere, snapshot.slot_root())
    snapshot.sweep_slots()
    assert snapshot.take_slot() is None
    assert (elsewhere / "0" / "keep.txt").read_text() == "mine"


def test_a_cli_that_cant_be_recorded_is_ended_and_its_turn_failed(env, no_spawn, monkeypatch):
    # codex-1: unrecorded, its slot could go to another job if the worker died.
    from agent_bus.db import HUMAN
    from agent_bus.service import Service
    from test_review_rounds import git_repo
    lib, _, _ = library(env)
    opt_in(env, str(lib))

    def broken(slot, pid):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(snapshot, "note_process", broken)
    bus = env["bus"]
    base, commit = git_repo(env["repo"])
    head = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(env["repo"]), base, head,
                                             read_repos=[str(lib)])["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert not bus.review_standings(tid)["complete"]
    texts = [e["text"] for e in bus.events(tid)]
    assert any("could not record the CLI as reading its read slot" in t for t in texts), texts


def test_an_unreadable_or_garbled_record_keeps_the_slot_taken(env):
    snapshot.make_slots()
    p = snapshot._procs(0)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("not-a-pid -\n")
    assert snapshot.take_slot(lambda q: q == snapshot.slot_paths()[0]) is None
    p.write_bytes(b"\xff\xfe")
    assert snapshot.take_slot(lambda q: q == snapshot.slot_paths()[0]) is None
    p.unlink()
    assert snapshot.take_slot(lambda q: q == snapshot.slot_paths()[0]) is not None
