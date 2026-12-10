"""#273: a resumed review turn that may run commands, on the same head (a pushback reply or a
repair), runs in a new copy too, so it gets the moved note and the copy's path like a new head's."""
import json
import os

from agent_bus import prompts, snapshot
from agent_bus.service import Service

from test_peer_commands import opt_in
from test_review_rounds import calls, git_repo, run_job

FINDING = {"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}


def resumed_in_a_new_copy(env, tid):
    c = calls(env)[-1]
    assert "resume" in c["argv"] and c["cwd"].startswith(str(snapshot.work_root() / tid) + os.sep)
    return c


def test_a_same_head_pushback_that_runs_commands_is_told_its_directory_moved(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(FINDING))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]
    claude.send("Not a bug.", thread=tid)
    claude.request_review("codex", str(repo), base, h1, prev_head_commit_id=h1)
    run_job(bus, tid)
    c = resumed_in_a_new_copy(env, tid)
    assert c["cwd"] != first["cwd"] and "push back" in c["prompt"]
    assert f"writable copy of head {h1}" in c["prompt"] and f"paths are gone:\n{c['cwd']}\n" in c["prompt"]
    assert prompts.SNAPSHOT_GONE not in c["prompt"]


def test_a_resumed_repair_that_runs_commands_gets_the_copys_path_and_the_moved_note(env, no_spawn, monkeypatch):
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", "No JSON here.")
    monkeypatch.setenv("FAKE_REPAIR_CODEX", json.dumps({"verdict": "approve", "summary": "ok", "findings": []}))
    tid = Service(bus, "claude", bus.register_session("claude")).request_review("codex", str(repo), base, h1)[
        "thread"]["id"]
    run_job(bus, tid)
    c = resumed_in_a_new_copy(env, tid)
    assert "Reply again with only" in c["prompt"] and "Diff from base" not in c["prompt"]
    assert c["prompt"].endswith(f"\nCopy of the head: {c['cwd']}" + prompts.SNAPSHOT_CWD_MOVED.format(path=c["cwd"]))


def test_a_repair_with_no_commands_gets_no_moved_note(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", "No JSON here.")
    monkeypatch.setenv("FAKE_REPAIR_CODEX", json.dumps({"verdict": "approve", "summary": "ok", "findings": []}))
    tid = Service(bus, "claude", bus.register_session("claude")).request_review("codex", str(repo), base, h1)[
        "thread"]["id"]
    run_job(bus, tid)
    c = calls(env)[-1]
    assert "resume" in c["argv"] and "Diff from base" not in c["prompt"]
    assert c["prompt"].endswith("(and its body block, if you use one).")
