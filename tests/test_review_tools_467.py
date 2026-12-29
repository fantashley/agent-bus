"""#467: a repo whose reviewers run commands but have no test tools or dependencies, because nobody
set ``review_path`` or ``review_deps`` for it, is named to whoever requests a review, and in doctor."""
import json
import os
import subprocess

import pytest

from agent_bus import cli, reviewtools
from agent_bus import config as cfg
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_dead_worker_retry import die
from test_peer_commands import opt_in
from test_read_repos import set_repos
from test_review_rounds import git_repo

NODE = {"dir": "node_modules", "lockfile": "package-lock.json"}


def track(repo, *files):
    for f in files:
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)


def request(env, *files, reviewers=("codex",), **kw):
    base, commit = git_repo(env["repo"])
    track(env["repo"], *files)
    head = commit("one\n")
    svc = Service(env["bus"], HUMAN)
    return svc, base, head, commit, svc.request_review(None, str(env["repo"]), base, head,
                                                       reviewers=list(reviewers), **kw)


@pytest.mark.parametrize("reviewers", [("codex",), ("claude", "codex")])
def test_starting_a_review_names_the_missing_settings_once(env, no_spawn, reviewers):
    opt_in(env)
    svc, base, head, commit, res = request(env, "package-lock.json", reviewers=reviewers)
    note = res["reviewer_tools"]
    assert "`review_path`" in note and "`review_deps`" in note and "package-lock.json" in note and "human user" in note
    again = svc.request_review(None, str(env["repo"]), base, head, reviewers=list(reviewers))
    assert again["thread"]["id"] == res["thread"]["id"] and "reviewer_tools" not in again


def test_a_follow_up_says_nothing(env, no_spawn):
    opt_in(env)
    svc, base, head, commit, res = request(env, "go.mod")
    bus, tid = env["bus"], res["thread"]["id"]
    assert "review_deps" not in res["reviewer_tools"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()  # the fake codex asks for changes
    nxt = svc.request_review("codex", str(env["repo"]), base, commit("two\n"), prev_head_commit_id=head)
    assert nxt["thread"]["id"] == tid and nxt["thread"]["round"] == 2 and "reviewer_tools" not in nxt


@pytest.mark.parametrize("entry, files, reviewers", [
    ({"peer_commands": False}, ["package-lock.json"], ("codex",)),
    ({}, ["README.md", "tests/package-lock.json", "a/b/go.mod"], ("codex",)),
    ({"review_path": [], "review_deps": []}, ["package-lock.json"], ("codex",)),
    ({"review_path": ["/x/bin"]}, ["go.mod"], ("codex",)),
    ({}, ["package-lock.json"], ("copilot",)),  # it runs no commands
])
def test_nothing_is_said_where_nothing_is_missing(env, no_spawn, entry, files, reviewers):
    opt_in(env, **entry)
    assert "reviewer_tools" not in request(env, *files, reviewers=reviewers)[-1]


def test_nothing_is_said_without_snapshots_which_commands_need(env, no_spawn):
    opt_in(env)
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "max_snapshot_bytes": 0}))
    assert "reviewer_tools" not in request(env, "go.mod")[-1]
    assert reviewtools.survey(cfg.Config.load()) == []


@pytest.mark.parametrize("off", [{"max_snapshot_bytes": 0}, {"repos": []}])
def test_nothing_is_looked_at_where_reviewers_run_no_commands(env, no_spawn, monkeypatch, off):
    opt_in(env)
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = {**json.loads(conf.read_text()), **off}
    if "repos" in off:
        data["repos"] = [str(env["tmp"])]
    conf.write_text(json.dumps(data))
    looked = []
    monkeypatch.setattr(reviewtools, "files_at", lambda *a: looked.append(a) or [])
    monkeypatch.setattr(Service, "_runs_commands", staticmethod(lambda *a: looked.append(a) or True))
    request(env, "go.mod")
    reviewtools.survey(cfg.Config.load())
    assert looked == []


def test_a_name_that_isnt_utf8_can_be_printed(env, monkeypatch):
    opt_in(env)
    git_repo(env["repo"])
    monkeypatch.setattr(reviewtools, "files_at", lambda *a: [os.fsdecode(b"\xff/go.mod")])
    [gap] = reviewtools.survey(cfg.Config.load())
    assert gap["missing"] == {"review_path": "\\xff/go.mod"} and str(gap).encode()


def test_the_retry_of_a_dead_first_pass_says_nothing_again(env, no_spawn):
    opt_in(env)
    svc, base, head, _, res = request(env, "go.mod", reviewers=("codex", "claude"))
    assert "reviewer_tools" in res
    die(env["bus"], res["thread"]["id"])
    again = svc.request_review(None, str(env["repo"]), base, head, reviewers=["codex", "claude"])
    assert again["job"]["id"] != res["job"]["id"] and again["thread"]["round"] == 1 and "reviewer_tools" not in again


def test_the_files_looked_at_are_the_roots_and_one_directory_down(env, monkeypatch):
    base, commit = git_repo(env["repo"])
    track(env["repo"], "go.mod", "web/yarn.lock", "*/x", "a/b/go.mod", "tests/go.mod")
    head = commit("one\n")
    assert sorted(reviewtools.files_at(str(env["repo"]), head)) == ["*/x", "a.txt", "go.mod", "web/yarn.lock"]
    assert reviewtools.files_at(str(env["repo"]), "f" * 40) == []
    monkeypatch.setenv("GIT_GLOB_PATHSPECS", "1")  # git refuses it beside GIT_LITERAL_PATHSPECS
    assert "web/yarn.lock" in reviewtools.files_at(str(env["repo"]), head)
    subprocess.run(["git", "config", "remote.o.promisor", "true"], cwd=env["repo"], check=True)
    assert reviewtools.files_at(str(env["repo"]), head) == []  # git might fetch


def test_missing_goes_by_the_covering_entries_and_the_projects_own_lockfiles(env):
    repo, parent = str(env["repo"]), {"path": str(env["tmp"]), "peer_commands": True}
    look = lambda *files: reviewtools.missing(cfg.Config.load(), repo, files)  # noqa: E731
    set_repos(env, [parent])
    assert look("web/pnpm-lock.yaml", "Cargo.lock") == {"review_path": "Cargo.lock", "review_deps": "web/pnpm-lock.yaml"}
    set_repos(env, [{**parent, "review_path": ["/x/bin"]}, repo])
    assert look("package-lock.json") == {"review_deps": "package-lock.json"}
    set_repos(env, [parent, {"path": repo, "review_deps": [NODE]}])
    assert look("package-lock.json") == {"review_path": "package-lock.json"}


def test_a_failure_to_look_never_fails_the_request(env, no_spawn, monkeypatch):
    opt_in(env)
    monkeypatch.setattr(reviewtools, "files_at", lambda *a: 1 / 0)
    assert request(env, "go.mod")[-1]["job"]["status"] == "queued"


def test_doctor_lists_the_repos_an_entry_or_its_parent_allows(env, capsys):
    top = env["tmp"] / "projects"
    for name, lock in (("app", "package-lock.json"), ("tool", "go.mod"), ("docs", "README.md")):
        (top / name).mkdir(parents=True)
        git_repo(top / name)[1]
        track(top / name, lock)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "lock"], cwd=top / name,
                       check=True)
    (top / "plain").mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(top / "app"), str(top / "bare.git")], check=True)
    set_repos(env, [str(env["repo"]), {"path": str(top), "peer_commands": True},
                    {"path": str(top / "tool"), "review_path": []}, str(env["tmp"] / "gone")])
    want = [{"repo": str(top / name), "missing": {"review_path": "package-lock.json",
                                                  "review_deps": "package-lock.json"}} for name in ("app", "bare.git")]
    assert cli.main(["doctor", "--json", "--repo", str(env["repo"])]) == 0
    assert json.loads(capsys.readouterr().out)["reviewer_tools"] == want
    assert cli.main(["doctor", "--repo", str(env["repo"])]) == 0
    out = capsys.readouterr().out
    assert f"{top}/app: review_path (package-lock.json), review_deps (package-lock.json)" in out and "tool" not in \
        out.split("Reviewers run commands")[1].split("(README")[0].replace("test tools", "")
    assert cli.main(["doctor", "--agent", "codex", "--repo", str(env["repo"])]) == 0
    assert "Reviewers run commands" not in capsys.readouterr().out
