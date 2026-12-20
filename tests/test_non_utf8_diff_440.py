"""#440: git treats a file with no NUL bytes as text whatever its encoding, so a review diff
can hold bytes that aren't UTF-8.  The review runs, with those bytes replaced."""
import json

from agent_bus.service import Service
from agent_bus.worker import Worker

from test_git import git_repo, no_jj  # noqa: F401 (fixture)


def test_a_latin1_file_in_the_diff_doesnt_crash_the_review(env, no_spawn, no_jj):
    repo, bus = env["repo"], env["bus"]
    sh = git_repo(repo)
    base = sh("git", "rev-parse", "HEAD")
    (repo / "latin1.txt").write_bytes(b"caf\xe9 \xff\xfe\n")
    sh("git", "add", "latin1.txt")
    sh("git", "commit", "-qm", "latin-1")
    head1 = sh("git", "rev-parse", "HEAD")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, head1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    verdicts = [m for m in bus.history(tid)["messages"] if m["kind"] == "review_verdict"]
    assert verdicts and verdicts[-1]["data"]["head_commit_id"] == head1
    first = json.loads(env["log"].read_text().splitlines()[0])
    assert "+caf\ufffd \ufffd\ufffd" in first["prompt"]
    # The follow-up pass's interdiff too.
    (repo / "latin1.txt").write_bytes(b"na\xefve\n")
    sh("git", "commit", "-qam", "more latin-1")
    head2 = sh("git", "rev-parse", "HEAD")
    claude.request_review("codex", str(repo), base, head2, prev_head_commit_id=head1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    second = json.loads(env["log"].read_text().splitlines()[-1])
    assert "Interdiff" in second["prompt"] and "+na\ufffdve" in second["prompt"]
