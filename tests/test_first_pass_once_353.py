"""#353: a first pass's short block says what the copy holds and how to read within the output limit,
so the reading notes after it don't repeat them (codex in t-236a55, t-a634de and t-a5672c); with a
full copy the history commands shrink to one lookup of a file at another commit, unless the prompt's
diff or commit log was cut short (codex-1 of t-1d7712); a resumed pass whose copy is partial gets
that lookup at the head (codex-2)."""
import json
import subprocess

from agent_bus import prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service

from test_followup_top_339 import HIGH
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

HISTORY = "For history and the other pinned commits:"


def config(env, **kw):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **kw}))


def first_pass(env, monkeypatch, base, head):
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    tid = Service(env["bus"], HUMAN).request_review("codex", str(env["repo"]), base, head)["thread"]["id"]
    run_job(env["bus"], tid)
    return calls(env)[-1]["prompt"]


def test_a_full_copy_with_the_whole_diff_and_log_gets_one_lookup(env, no_spawn, monkeypatch):
    base, commit = git_repo(env["repo"])
    p = first_pass(env, monkeypatch, base, commit("one\n"))
    assert prompts.FIRST_HISTORY.format(commands="") in p and HISTORY not in p
    assert p.count("git -C") == 1 and "show <commit>:<path>" in p and "Reading the pinned head" not in p


def test_a_cut_diff_keeps_the_whole_set_of_history_commands(env, no_spawn, monkeypatch):
    config(env, max_diff_bytes=200)
    base, commit = git_repo(env["repo"])
    p = first_pass(env, monkeypatch, base, commit("".join(f"line {i}\n" for i in range(200))))
    assert "[... diff truncated" in p
    assert HISTORY in p and "--no-textconv" in p and "log --format" in p
    assert prompts.FIRST_HISTORY.format(commands="") not in p


def test_a_cut_commit_log_keeps_the_whole_set_of_history_commands(env, no_spawn, monkeypatch):
    base, commit = git_repo(env["repo"])
    for i in range(21):
        head = commit(f"{i}\n")
    p = first_pass(env, monkeypatch, base, head)
    assert "[... only the newest 20 commits are listed ...]" in p
    assert HISTORY in p and "log --format" in p


def test_a_resumed_pass_on_a_partial_copy_can_read_outside_it_at_the_head(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    _, commit = git_repo(repo)
    (repo / "big").mkdir()
    (repo / "big" / "blob.bin").write_bytes(b"x" * 5000)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    base = commit("mid\n")  # the big file is in the base: the change stays small
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]["prompt"]
    assert prompts.FIRST_HISTORY.format(commands="") in first and "The copy is partial" not in first
    # The cap drops under the tree's size: this pass's copy is partial.
    config(env, max_snapshot_bytes=1000)
    h2 = commit("two\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    c = calls(env)[-1]
    assert "resume" in c["argv"]
    p = c["prompt"]
    assert "The copy is partial" in p
    lookup = prompts.SPARSE_HEAD_LOOKUP.format(commands=prompts.FIRST_HISTORY_GIT.format(
        repo=str(repo), commit=h2))
    assert lookup in p and p.index("The copy is partial") < p.index(lookup)
