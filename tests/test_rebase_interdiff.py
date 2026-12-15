"""#75: a follow-up after a rebase gets a rebase-aware interdiff, not main's changes."""
import json
import os
import re
import shutil
import subprocess

import pytest

from agent_bus.service import Service
from agent_bus.worker import Worker
from fake_peer_argv import resumed

BOTH = ["codex", "antigravity"]


def _git_version():
    try:
        out = subprocess.run(["git", "version"], capture_output=True, text=True).stdout.split()[2]
        return tuple(int(x) for x in out.split(".")[:2])
    except (OSError, IndexError, ValueError):
        return (0, 0)


# `git merge-tree --merge-base` is git 2.40+; older ones always get the full diff.
pytestmark = pytest.mark.skipif(_git_version() < (2, 40), reason="needs git 2.40+")
FOLLOWUP = "The change you reviewed earlier in this conversation"


def calls(env):
    return [json.loads(l) for l in env["log"].read_text().splitlines()] if env["log"].exists() else []


def run_job(bus, tid):
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()


class Repo:
    """A plain git repo with a main line and a one-commit change on top of it."""

    def __init__(self, path):
        if not shutil.which("git"):
            pytest.skip("git not installed")
        self.path = path
        self.env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        self.git("init", "-q", "-b", "main")
        self.m1 = self.commit({"a.txt": "one\ntwo\nthree\n"}, "base")

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.path, check=True, capture_output=True, text=True,
                              env=self.env).stdout.strip()

    def commit(self, files, msg, parent=None):
        """Commit ``files`` (None deletes) on top of ``parent`` (default: the current HEAD)."""
        if parent:
            self.git("checkout", "-q", "--detach", parent)
        for name, text in files.items():
            if text is None:
                self.git("rm", "-q", name)
            else:
                (self.path / name).write_text(text)
                self.git("add", name)
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD")

    def objects(self):
        return self.git("count-objects", "-v")


@pytest.fixture(autouse=True)
def no_user_git_config(monkeypatch):
    """The developer's own git config (say, a merge driver) mustn't change the outcome."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(env):
    return Repo(env["repo"])


def reviewed(env, repo, files, reviewers=None):
    """A change (``files`` on main's first commit) that codex (or ``reviewers``) reviewed."""
    f1 = repo.commit(files, "change", parent=repo.m1)
    bus = env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    kw = {"reviewers": reviewers} if reviewers else {}
    tid = claude.request_review(None if reviewers else "codex", str(repo.path), repo.m1, f1, **kw)["thread"]["id"]
    run_job(bus, tid)
    return bus, claude, tid, f1


def followup(env, claude, bus, tid, repo, base, head, prev, reviewers=None):
    kw = {"reviewers": reviewers} if reviewers else {}
    claude.request_review(None if reviewers else "codex", str(repo.path), base, head, prev_head_commit_id=prev, **kw)
    run_job(bus, tid)
    return calls(env)[-1]


def test_pure_rebase_says_so_and_leaves_out_mains_changes(env, no_spawn, repo):
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"})
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE\n"}, "change", parent=m2)
    before = repo.objects()
    last = followup(env, claude, bus, tid, repo, m2, f2, f1)
    assert resumed(last["argv"]) is True  # the session is kept
    p = last["prompt"]
    assert FOLLOWUP in p and f"you last reviewed {f1}" in p
    assert f"base moved from {repo.m1} to {m2}" in p and "pure rebase" in p
    assert "Interdiff since the head you last reviewed (rebase-aware: old head" in p and "MAIN-CHANGE" not in p and "FEATURE" not in p
    assert repo.objects() == before  # the replay wrote nothing to the repository
    v = bus.last_verdict(tid, "codex")["data"]
    assert (v["head_commit_id"], v["base_commit_id"]) == (f2, m2)


def test_rebase_with_a_change_of_its_own_shows_only_that(env, no_spawn, repo):
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"})
    m2 = repo.commit({"a.txt": "one\ntwo\nthree\nMAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE-V2\n"}, "change", parent=m2)
    last = followup(env, claude, bus, tid, repo, m2, f2, f1)
    p = last["prompt"]
    assert resumed(last["argv"]) is True and FOLLOWUP in p
    assert "Interdiff since the head you last reviewed (rebase-aware: old head" in p and f"base moved from {repo.m1}" in p
    assert "-FEATURE\n+FEATURE-V2" in p and "MAIN-CHANGE" not in p and "pure rebase" not in p
    # The commits, old against new (#135): this one is rewritten, so it is dropped and added.
    assert f"git range-diff of {repo.m1[:12]}..{f1[:12]} against {m2[:12]}..{f2[:12]}" in p
    assert re.search(r"1:  [0-9a-f]+ < -:  -+ change\n-:  -+ > 1:  [0-9a-f]+ change", p)
    assert "main moves on" not in p


def test_range_diff_marks_a_commit_changed_in_the_rebase(env, no_spawn, repo):
    body = "".join(f"line {i}\n" for i in range(20))
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": body})
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": body.replace("line 7\n", "line seven\n")}, "change", parent=m2)
    p = followup(env, claude, bus, tid, repo, m2, f2, f1)["prompt"]
    assert re.search(r"1:  [0-9a-f]+ ! 1:  [0-9a-f]+ change\n", p) and "-+line 7\n    ++line seven" in p


def test_pure_rebase_range_diff_pairs_the_commits_and_is_capped(env, no_spawn, repo, monkeypatch):
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"})
    f1b = repo.commit({"d.txt": "MORE\n"}, "second commit", parent=f1)
    claude.request_review("codex", str(repo.path), repo.m1, f1b, prev_head_commit_id=f1)
    run_job(bus, tid)
    assert "range-diff" not in calls(env)[-1]["prompt"]  # same base: no rebase, no range-diff
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE\n"}, "change", parent=m2)
    f2b = repo.commit({"d.txt": "MORE\n", "e.txt": "ADDED\n"}, "second commit, ```reworked```", parent=f2)
    monkeypatch.setattr("agent_bus.worker.RANGE_DIFF_MAX", 120)
    p = followup(env, claude, bus, tid, repo, m2, f2b, f1b)["prompt"]
    assert "rebase-aware" in p and re.search(r"1:  [0-9a-f]+ = 1:  [0-9a-f]+ change\n", p)
    assert "[... range-diff truncated; the diff below has the content ...]" in p
    assert "\n````text\n" in p and "```reworked```" in p  # a commit message can't close the fence
    monkeypatch.setattr("agent_bus.worker.RANGE_DIFF_COMMITS", 1)  # f2b's change has two commits
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    refs = {"repo": str(repo.path), "prev_head_commit_id": f1b, "base_commit_id": m2, "head_commit_id": f2b}
    assert w.range_diff_note(refs, repo.m1) == ""
    monkeypatch.setattr("agent_bus.worker.RANGE_DIFF_COMMITS", 2)
    assert "````text" in w.range_diff_note(refs, repo.m1)
    # Commit messages come out as UTF-8 whatever the log encoding (codex-5).
    repo.git("config", "i18n.logOutputEncoding", "UTF-16")
    monkeypatch.setattr("agent_bus.worker.RANGE_DIFF_MAX", 4_000)
    assert "second commit, ```reworked```" in w.range_diff_note(refs, repo.m1)
    # A long one is read only up to what can be shown, then cut (codex-6).
    monkeypatch.setattr("agent_bus.worker.RANGE_DIFF_MAX", 10)
    note = w.range_diff_note(refs, repo.m1)
    assert note.count("range-diff truncated") == 1 and len(note) < len(prompts_range_diff()) + 200


def test_range_diff_is_skipped_when_a_textconv_filter_is_configured(env, no_spawn, repo):
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"})
    repo.git("config", "diff.evil.textconv", "touch TEXTCONV-RAN; cat")
    m2 = repo.commit({".gitattributes": "*.txt diff=evil\n", "c.txt": "MAIN\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE-V2\n"}, "change", parent=m2)
    p = followup(env, claude, bus, tid, repo, m2, f2, f1)["prompt"]
    assert "rebase-aware" in p and "range-diff" not in p
    assert not (repo.path / "TEXTCONV-RAN").exists()


def prompts_range_diff():
    from agent_bus import prompts
    return prompts.RANGE_DIFF


def assert_full_diff(env, bus, tid, last, why):
    assert resumed(last["argv"]) is False
    assert FOLLOWUP not in last["prompt"] and "Diff from base to head" in last["prompt"]
    notice = [m for m in bus.history(tid)["messages"] if m["sender"] == "system" and "requested from" in m["body"]]
    assert f"Full diff: the base changed and {why}" in notice[-1]["body"]


def test_conflicting_rebase_falls_back_to_the_full_diff(env, no_spawn, repo):
    bus, claude, tid, f1 = reviewed(env, repo, {"a.txt": "one\nFEATURE\nthree\n"})
    m2 = repo.commit({"a.txt": "one\nMAIN-CHANGE\nthree\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"a.txt": "one\nMAIN-CHANGE FEATURE\nthree\n"}, "change, conflict resolved", parent=m2)
    last = followup(env, claude, bus, tid, repo, m2, f2, f1)
    assert_full_diff(env, bus, tid, last, "replaying the previous head onto the new base conflicts")
    assert f"Previous head (already reviewed): {f1}" in last["prompt"]
    # The commits still pair up, next to the full diff (codex-4).
    p = last["prompt"]
    assert "The change's base moved since your last verdict.\nThe commits, old against new" in p
    assert re.search(r"-:  -+ > 1:  [0-9a-f]+ change, conflict resolved\n", p)
    assert p.index("git range-diff of") < p.index("Diff from base to head")


def test_missing_old_base_falls_back_to_the_full_diff(env, no_spawn, repo):
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"})
    gone = "0123456789abcdef0123456789abcdef01234567"
    m = bus.last_verdict(tid, "codex")  # as if that base had since been garbage-collected
    bus.conn.execute("UPDATE messages SET data=? WHERE id=?",
                     (json.dumps({**m["data"], "base_commit_id": gone}), m["id"]))
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE\n"}, "change", parent=m2)
    last = followup(env, claude, bus, tid, repo, m2, f2, f1)
    assert_full_diff(env, bus, tid, last, f"commit {gone} is not in the repository")


def test_interdiff_bigger_than_the_full_diff_falls_back(env, no_spawn, repo):
    big = "".join(f"line {i}\n" for i in range(500))
    bus, claude, tid, f1 = reviewed(env, repo, {"big.txt": big})
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"small.txt": "small\n"}, "a much smaller change", parent=m2)
    last = followup(env, claude, bus, tid, repo, m2, f2, f1)
    assert_full_diff(env, bus, tid, last, "the rebase-aware interdiff is bigger than the full diff")
    assert "+small" in last["prompt"] and "line 499" not in last["prompt"]


def test_configured_merge_driver_falls_back_without_running_it(env, no_spawn, repo):
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"})
    repo.git("config", "merge.mine.driver", "touch DRIVER-RAN; false")
    m2 = repo.commit({".gitattributes": "* merge=mine\n", "b.txt": "MAIN\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE\n"}, "change", parent=m2)
    last = followup(env, claude, bus, tid, repo, m2, f2, f1)
    assert_full_diff(env, bus, tid, last, "it has a custom merge driver configured")
    assert not (repo.path / "DRIVER-RAN").exists()


def test_several_reviewers_get_the_rebase_aware_interdiff(env, no_spawn, repo, monkeypatch):
    monkeypatch.setenv("FAKE_APPROVE", "codex,antigravity")
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"}, reviewers=BOTH)
    assert bus.review_standings(tid)["complete"]
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": "FEATURE\n"}, "change", parent=m2)
    res = claude.request_review(None, str(repo.path), m2, f2, prev_head_commit_id=f1, reviewers=BOTH)
    assert res["review"]["pending"] == BOTH  # a new base still needs new approvals
    run_job(bus, tid)
    later = calls(env)[2:]
    assert [c["agent"] for c in later] == BOTH
    for c in later:
        p = c["prompt"]
        assert FOLLOWUP in p and "pure rebase" in p and "MAIN-CHANGE" not in p, c["agent"]
    st = bus.review_standings(tid)
    assert st["complete"] and all(r["base_commit_id"] == m2 for r in st["reviewers"].values())


def test_several_reviewers_fall_back_on_a_conflict(env, no_spawn, repo, monkeypatch):
    monkeypatch.setenv("FAKE_APPROVE", "codex,antigravity")
    bus, claude, tid, f1 = reviewed(env, repo, {"a.txt": "one\nFEATURE\nthree\n"}, reviewers=BOTH)
    m2 = repo.commit({"a.txt": "one\nMAIN-CHANGE\nthree\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"a.txt": "one\nMAIN-CHANGE FEATURE\nthree\n"}, "change", parent=m2)
    claude.request_review(None, str(repo.path), m2, f2, prev_head_commit_id=f1, reviewers=BOTH)
    run_job(bus, tid)
    for c in calls(env)[2:]:
        assert FOLLOWUP not in c["prompt"] and "Diff from base to head" in c["prompt"]
    assert bus.review_standings(tid)["complete"]


@pytest.mark.parametrize("colocate", [True, False])
def test_jj_repo_gets_the_rebase_aware_interdiff(env, no_spawn, colocate):
    """jj repos too, colocated or not (git reads a non-colocated repo's backing store)."""
    if shutil.which("jj") is None or shutil.which("git") is None:
        pytest.skip("jj and git needed")
    path = env["repo"]
    sh = lambda *a: subprocess.run(a, cwd=path, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    sh("jj", "git", "init", "--colocate" if colocate else "--no-colocate")
    rev = lambda r: sh("jj", "log", "--no-graph", "-r", r, "-T", "commit_id")  # noqa: E731
    (path / "a.txt").write_text("hello\n")
    sh("jj", "file", "track", "a.txt")
    sh("jj", "commit", "-m", "base")
    (path / "b.txt").write_text("FEATURE\n")
    sh("jj", "file", "track", "b.txt")
    sh("jj", "describe", "-m", "change")
    m1, f1 = rev("@-"), rev("@")
    change = sh("jj", "log", "--no-graph", "-r", "@", "-T", "change_id")
    bus = env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(path), m1, f1)["thread"]["id"]
    run_job(bus, tid)
    sh("jj", "new", m1, "-m", "main moves on")
    (path / "c.txt").write_text("MAIN-CHANGE\n")
    sh("jj", "file", "track", "c.txt")
    m2 = rev("@")
    sh("jj", "rebase", "-r", f1, "-d", m2)
    f2 = rev(change)
    claude.request_review("codex", str(path), m2, f2, prev_head_commit_id=f1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert FOLLOWUP in p and "pure rebase" in p and "MAIN-CHANGE" not in p
    # git's range-diff only where git reads the repository itself (#135).
    assert ("git range-diff of" in p) == colocate


# #358: git's hunk-header context (its funcname heuristic) names a line that isn't the enclosing
# function, or echoes a changed one; every diff in a prompt leaves it empty.
BAIT = "".join(f"line {i}\n" for i in range(30))  # the heuristic would pick "line N"


def test_hunk_headers_carry_no_context_in_any_diff_of_a_prompt(env, no_spawn, repo):
    repo.m1 = repo.commit({"b.txt": BAIT}, "bait", parent=repo.m1)
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": BAIT.replace("line 20\n", "line twenty\n")})
    first = calls(env)[-1]["prompt"]
    assert "\n@@ -18,7 +18,7 @@\n line 17\n" in first and "@@ line" not in first
    f1b = repo.commit({"b.txt": BAIT.replace("line 20\n", "line XX\n")}, "change", parent=repo.m1)
    p = followup(env, claude, bus, tid, repo, repo.m1, f1b, f1)["prompt"]  # same-base interdiff
    assert "\n@@ -18,7 +18,7 @@\n line 17\n line 18\n line 19\n-line twenty\n+line XX\n" in p and "@@ line" not in p
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"b.txt": BAIT.replace("line 20\n", "line YY\n")}, "change", parent=m2)
    p = followup(env, claude, bus, tid, repo, m2, f2, f1b)["prompt"]  # rebase-aware, with a range-diff
    assert "rebase-aware" in p and "\n@@ -18,7 +18,7 @@\n line 17\n line 18\n line 19\n-line XX\n+line YY\n" in p
    assert re.search(r"1:  [0-9a-f]+ ! 1:  [0-9a-f]+ change\n", p) and "\n    @@ b.txt\n" in p
    assert "@@ line" not in p and "b.txt: line" not in p


def test_the_repositorys_attributes_and_config_run_nothing_and_name_nothing(env, no_spawn, repo):
    # A diff driver's textconv and external diff are commands; its xfuncname picks the header.
    repo.git("config", "diff.evil.textconv", "touch TEXTCONV-RAN; cat")
    repo.git("config", "diff.evil.command", "touch EXTDIFF-RAN; false")
    repo.git("config", "diff.external", "touch EXTERNAL-RAN; false")
    repo.git("config", "diff.evil.xfuncname", "^(.*)$")
    repo.m1 = repo.commit({"b.txt": BAIT, ".gitattributes": "* diff=evil\n"}, "bait", parent=repo.m1)
    bus, claude, tid, f1 = reviewed(env, repo, {"b.txt": BAIT.replace("line 20\n", "INJECTED\n")})
    assert (repo.path / ".gitattributes").exists()  # checked out, where git reads it
    p = calls(env)[-1]["prompt"]
    assert "\n@@ -18,7 +18,7 @@\n line 17\n line 18\n line 19\n-line 20\n+INJECTED\n" in p and "@@ line" not in p
    assert not any((repo.path / f).exists() for f in ("TEXTCONV-RAN", "EXTDIFF-RAN", "EXTERNAL-RAN"))


def test_range_diff_header_a_path_and_its_context_could_both_name_is_bare(env, no_spawn, repo):
    # Both "f" and "f: line 19" change; git's header for a hunk in f reads "@@ f: line 19" (codex-1).
    repo.m1 = repo.commit({"f": BAIT, "f: line 19": BAIT}, "bait", parent=repo.m1)
    bus, claude, tid, f1 = reviewed(env, repo, {"f": BAIT.replace("line 23\n", "A\n"),
                                                "f: line 19": BAIT.replace("line 3\n", "B\n")})
    m2 = repo.commit({"c.txt": "MAIN-CHANGE\n"}, "main moves on", parent=repo.m1)
    f2 = repo.commit({"f": BAIT.replace("line 23\n", "C\n"), "f: line 19": BAIT.replace("line 3\n", "B\n")},
                     "change", parent=m2)
    p = followup(env, claude, bus, tid, repo, m2, f2, f1)["prompt"]
    assert re.search(r"1:  [0-9a-f]+ ! 1:  [0-9a-f]+ change\n", p) and "-+A\n    ++C\n" in p
    assert "\n    @@\n" in p and "@@ f: line" not in p


# --- #392: a stacked change whose head merged its parent's newer tip in ---

class Stack:
    """A parent change (p1 on main) with a stacked change on it (f1), reviewed as p1..f1; then
    the parent gets a fix (p2), merged into the stacked change (merge), which adds its own (f2)."""

    def __init__(self, env, repo, own_fix=True):
        self.repo = repo
        self.p1 = repo.commit({"parent.txt": "PARENT\n"}, "parent change", parent=repo.m1)
        self.f1 = repo.commit({"b.txt": "FEATURE\n"}, "change", parent=self.p1)
        self.p2 = repo.commit({"parent.txt": "PARENT-FIX\n"}, "parent fix", parent=self.p1)
        self.bus = env["bus"]
        self.claude = Service(self.bus, "claude", self.bus.register_session("claude"))
        self.tid = self.claude.request_review("codex", str(repo.path), self.p1, self.f1)["thread"]["id"]
        run_job(self.bus, self.tid)
        self.merge = self.merged(self.f1, self.p2)
        self.f2 = repo.commit({"b.txt": "FEATURE-V2\n"}, "own fix", parent=self.merge) if own_fix else self.merge

    def merged(self, first, second):
        self.repo.git("checkout", "-q", "--detach", first)
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge the parent", second)
        return self.repo.git("rev-parse", "HEAD")

    def notice(self):
        return [m["body"] for m in self.bus.history(self.tid)["messages"]
                if m["sender"] == "system" and m["body"].startswith("Review follow-up requested")][-1]


def test_merged_parent_with_the_new_base_shows_only_the_changes_own_diff(env, no_spawn, repo):
    s = Stack(env, repo)
    p = followup(env, s.claude, s.bus, s.tid, repo, s.p2, s.f2, s.f1)["prompt"]
    assert FOLLOWUP in p and f"base moved from {s.p1} to {s.p2}" in p and "rebase-aware" in p
    assert "-FEATURE\n+FEATURE-V2" in p and "PARENT-FIX" not in p and "merged another history in" not in p
    assert 'is "pre_existing"; one this change\'s own code' in p
    assert "pass base_commit_id=" not in s.notice()


def test_merge_of_the_new_base_alone_is_a_pure_base_update(env, no_spawn, repo):
    s = Stack(env, repo, own_fix=False)
    p = followup(env, s.claude, s.bus, s.tid, repo, s.p2, s.f2, s.f1)["prompt"]
    assert "pure base update" in p and "(empty diff: a pure base update)" in p and "PARENT-FIX" not in p


def test_merged_parent_on_the_old_base_is_named_to_reviewer_and_requester(env, no_spawn, repo):
    s = Stack(env, repo)
    last = followup(env, s.claude, s.bus, s.tid, repo, s.p1, s.f2, s.f1)
    assert resumed(last["argv"]) is True
    p = last["prompt"]
    # Nothing is taken out: the parent's fix is still in the interdiff, with a note on it.
    assert "same base" in p and "-FEATURE\n+FEATURE-V2" in p and "-PARENT\n+PARENT-FIX" in p
    assert (f"merge commit {s.merge[:12]}\nbrought in 1 commit up to {s.p2}.\nThe review's base is still "
            f"{s.p1[:12]}") in p
    assert '"pre_existing"' in p and "they are part of this change like the rest" in p
    assert p.index("merged another history in") < p.index("Interdiff since the head you last reviewed")
    n = s.notice()
    assert f"pass base_commit_id={s.p2} on the next request" in n and f"merge {s.merge[:12]}" in n
    # The requester does: the next pass replays the last head onto that tip.
    f3 = repo.commit({"b.txt": "FEATURE-V3\n"}, "own fix 2", parent=s.f2)
    p = followup(env, s.claude, s.bus, s.tid, repo, s.p2, f3, s.f2)["prompt"]
    assert "-FEATURE-V2\n+FEATURE-V3" in p and "PARENT-FIX" not in p and "merged another history in" not in p


def no_merge_note(env, s, repo, head):
    p = followup(env, s.claude, s.bus, s.tid, repo, s.p1, head, s.f1)["prompt"]
    assert FOLLOWUP in p and "merged another history in" not in p
    assert "pass base_commit_id=" not in s.notice()


def test_no_merge_note_without_a_merge(env, no_spawn, repo):
    s = Stack(env, repo)
    no_merge_note(env, s, repo, repo.commit({"b.txt": "FEATURE-V2\n"}, "own fix", parent=s.f1))


def test_no_merge_note_when_the_last_head_is_the_merged_in_side(env, no_spawn, repo):
    """The parent's tip first, the reviewed head second: the first-parent chain misses it."""
    s = Stack(env, repo)
    no_merge_note(env, s, repo, s.merged(s.p2, s.f1))


def test_no_merge_note_for_two_merges(env, no_spawn, repo):
    s = Stack(env, repo)
    p3 = repo.commit({"parent.txt": "PARENT-FIX-2\n"}, "parent fix 2", parent=s.p2)
    no_merge_note(env, s, repo, s.merged(s.f2, p3))


def test_no_merge_note_for_a_side_that_is_not_on_the_base(env, no_spawn, repo):
    s = Stack(env, repo)
    other = repo.commit({"c.txt": "OTHER\n"}, "elsewhere", parent=repo.m1)
    no_merge_note(env, s, repo, s.merged(s.f1, other))


def test_requester_hints_name_the_new_base(env, no_spawn, repo):
    from agent_bus import worker
    bus, claude, tid, _f1 = reviewed(env, repo, {"b.txt": "FEATURE\n"}, reviewers=BOTH)  # codex asks for changes
    asked = [m["body"] for m in bus.history(tid)["messages"] if "requested changes at head" in m["body"]]
    assert asked and asked[-1].endswith(worker.NEW_BASE_HINT)
    assert claude.inbox(thread=tid)["next_action"].endswith(worker.NEW_BASE_HINT)
