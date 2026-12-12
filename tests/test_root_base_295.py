"""#295: a review of a repository's first commit, on a root base (the empty tree)."""
import json
import shutil

import pytest

from agent_bus import snapshot
from agent_bus.service import Service
from agent_bus.worker import Worker
from test_git import git_repo, no_jj  # noqa: F401  (no_jj is a fixture)

ROOT = "0" * 40


def prompts(env):
    return [json.loads(line)["prompt"] for line in env["log"].read_text().splitlines()]


def review_first_commit(env, sh, base, reviewers=None):
    """Review the repo's only commit on ``base``, then a fix on top as a follow-up."""
    repo, bus = env["repo"], env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    head1 = sh("git", "rev-parse", "HEAD")
    kw = {"reviewers": reviewers} if reviewers else {}
    res = claude.request_review(None if reviewers else "codex", str(repo), base, head1, **kw)
    tid = res["thread"]["id"]
    assert bus.thread(tid)["refs"]["base_commit_id"] == ROOT
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    first = prompts(env)[0]
    assert "new file mode" in first and "+hello" in first and "the empty tree" in first
    snap = snapshot.ensure(str(repo), tid, ROOT, head1, 10**7)
    assert snap.changed == ["a.txt"]
    snapshot.release(snap.hold)
    (repo / "a.txt").write_text("hello world\n")
    sh("git", "commit", "-qam", "fix")
    head2 = sh("git", "rev-parse", "HEAD")
    bus.conn.execute("UPDATE jobs SET status='done'")
    nxt = claude.request_review(None if reviewers else "codex", str(repo), "root", head2,
                                prev_head_commit_id=head1, **kw)
    assert nxt["thread"]["id"] == tid
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    second = prompts(env)[-1]
    if reviewers:  # the other reviewer goes next, on the whole change
        assert "with every file added" in second and "+hello world" in second
    else:
        assert "Interdiff" in second and "-hello\n+hello world" in second
    return first


@pytest.mark.parametrize("base", ["root", "ROOT", ROOT, snapshot.EMPTY_TREE])
def test_first_commit_in_plain_git(env, no_spawn, no_jj, base):
    sh = git_repo(env["repo"])
    first = review_first_commit(env, sh, base)
    # The commit log lists the first commit; with a full copy, no git command names the base (#353).
    assert "base\n" in first and f"{ROOT}.." not in first and f"{ROOT}^" not in first
    assert "show <commit>:<path>" in first and "--no-textconv" not in first


def test_first_commit_with_no_copy_diffs_from_the_empty_tree(env, no_spawn, no_jj):
    # Without a copy the git commands are the way to read, base included (#295).
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "max_snapshot_bytes": 0}))
    sh = git_repo(env["repo"])
    repo, bus = env["repo"], env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), "root", sh("git", "rev-parse", "HEAD"))["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    first = prompts(env)[0]
    assert f"diff --no-ext-diff --no-textconv {snapshot.EMPTY_TREE} " in first
    assert f"{ROOT}.." not in first and f"{ROOT}^" not in first


@pytest.mark.parametrize("colocate", [True, False])
def test_first_commit_in_jj(env, no_spawn, colocate):
    if shutil.which("jj") is None:
        pytest.skip("jj not installed")
    if colocate:
        sh = git_repo(env["repo"])
        sh("jj", "git", "init", "--colocate")
        root = sh("jj", "log", "--no-graph", "-r", "root()", "-T", "commit_id")
        assert root == ROOT
        review_first_commit(env, sh, root, reviewers=["codex", "antigravity"])
    else:
        # A jj repo that isn't colocated: jj diffs, and git reads its backing store.
        repo = env["repo"]
        src = env["tmp"] / "src"
        src.mkdir()
        sh = git_repo(src)
        sh("jj", "git", "clone", "--no-colocate", str(src), str(repo))
        head = sh("git", "rev-parse", "HEAD")
        bus = env["bus"]
        claude = Service(bus, "claude", bus.register_session("claude"))
        tid = claude.request_review("codex", str(repo), "root", head)["thread"]["id"]
        Worker(bus, bus.jobs(tid)[-1]["id"]).run()
        first = prompts(env)[0]
        assert "new file mode" in first and "+hello" in first


def test_root_only_as_base(env, no_spawn, no_jj):
    sh = git_repo(env["repo"])
    head = sh("git", "rev-parse", "HEAD")
    claude = Service(env["bus"], "claude", env["bus"].register_session("claude"))
    with pytest.raises(ValueError, match="at least 7"):
        claude.request_review("codex", str(env["repo"]), head, "root")


def test_a_head_build_runs_a_root_base_review_only_if_it_handles_one():
    """antigravity-1: an older head's worker would hand git the all-zero id."""
    from agent_bus import headbuild
    assert "root_base" in headbuild.FEATURES
