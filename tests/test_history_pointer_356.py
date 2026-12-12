"""#356: a resumed pass points back at the way of reading other commits that its session's first
pass was given (codex's debrief on t-1d7712): a full copy's one lookup (#353), or the whole set of
git/jj history commands when the first pass's copy was partial or its diff or log was cut short.
A session with no record of it (from an earlier build) is given the lookup itself."""
import subprocess

from agent_bus import prompts, worker
from agent_bus.service import Service

from test_first_pass_once_353 import HISTORY, config
from test_followup_top_339 import HIGH
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

LOOKUP = prompts.HISTORY_LOOKUP_KNOWN.format(tools="git")


def passes(env, monkeypatch, first_head, pushback=False):
    """A first pass at the head ``first_head(commit)`` makes, then a resumed follow-up (or pushback)."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = first_head(commit)
    if isinstance(h1, tuple):  # (base, head)
        base, h1 = h1
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]["prompt"]
    if pushback:
        claude.send("codex-1: that path never runs.", thread=tid)
        h2 = h1
    else:
        h2 = commit("two\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    c = calls(env)[-1]
    assert "resume" in c["argv"]
    return first, c["prompt"], base, h2


def test_a_full_copys_session_is_pointed_at_its_one_lookup(env, no_spawn, monkeypatch):
    first, p, base, h2 = passes(env, monkeypatch, lambda commit: commit("one\n"))
    assert prompts.FIRST_HISTORY.format(commands="") in first
    assert prompts.HISTORY_POINTER_LOOKUP.format(base=base, how=LOOKUP) in p
    assert "Reading, history and sandbox rules" not in p and "git commands" not in p


def test_a_full_copys_pushback_is_pointed_at_its_one_lookup(env, no_spawn, monkeypatch):
    _, p, base, _ = passes(env, monkeypatch, lambda commit: commit("one\n"), pushback=True)
    assert prompts.HISTORY_BRIEF_LOOKUP.format(base=base, how=LOOKUP) in p
    assert "For history and the other pinned commits" not in p


def cut_diff(env):
    config(env, max_diff_bytes=200)
    return lambda commit: commit("".join(f"line {i}\n" for i in range(200)))


def test_a_cut_diffs_session_keeps_the_history_commands_pointer(env, no_spawn, monkeypatch):
    first, p, base, h2 = passes(env, monkeypatch, cut_diff(env))
    assert HISTORY in first
    assert prompts.HISTORY_POINTER.format(tools="git", base=base, head=h2) in p
    assert "Reading and sandbox rules" not in p


def test_a_cut_diffs_pushback_keeps_the_history_commands_note(env, no_spawn, monkeypatch):
    _, p, base, h1 = passes(env, monkeypatch, cut_diff(env), pushback=True)
    assert prompts.HISTORY_BRIEF.format(tools="git", base=base, head=h1) in p


def test_a_partial_copys_session_keeps_the_history_commands_pointer(env, no_spawn, monkeypatch):
    repo = env["repo"]

    def head(commit):
        (repo / "big").mkdir()
        (repo / "big" / "blob.bin").write_bytes(b"x" * 5000)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        base = commit("mid\n")  # the big file is in the base: the change stays small
        config(env, max_snapshot_bytes=1000)
        return base, commit("one\n")
    first, p, base, h2 = passes(env, monkeypatch, head)
    assert "The copy is partial" in first and HISTORY in first
    assert prompts.HISTORY_POINTER.format(tools="git", base=base, head=h2) in p


def test_a_session_with_no_record_is_given_the_lookup_itself(env, no_spawn, monkeypatch):
    # As a thread whose first pass ran on a build that didn't record it.
    monkeypatch.setattr(worker.Worker, "record_history", lambda *a, **k: None)
    _, p, base, _ = passes(env, monkeypatch, lambda commit: commit("one\n"))
    how = prompts.HISTORY_LOOKUP_SPELLED.format(commands=prompts.FIRST_HISTORY_GIT.format(
        repo=str(env["repo"]), commit="<commit>"))
    assert prompts.HISTORY_POINTER_LOOKUP.format(base=base, how=how) in p


def test_a_resumed_pass_keeps_its_sessions_record(env, no_spawn, monkeypatch):
    """A resumed prompt only points back, so the session's record stays its first pass's."""
    _, p, base, _ = passes(env, monkeypatch, cut_diff(env))
    rows = [e for e in env["bus"].events(env["bus"].threads()[0]["id"]) if e["kind"] == "history"]
    assert [r["text"].count('"form": "full"') for r in rows] == [1, 1]


def test_the_new_templates_are_installed_only():
    from agent_bus import headprompts
    for name in ("HISTORY_POINTER_LOOKUP", "HISTORY_BRIEF_LOOKUP", "HISTORY_LOOKUP_KNOWN", "HISTORY_LOOKUP_SPELLED"):
        assert name not in headprompts.NAMES
    assert set(headprompts.fields(prompts.HISTORY_BRIEF)) == {"tools", "base", "head"}
