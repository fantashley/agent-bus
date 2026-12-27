"""#118: review and discussion peers read other allow-listed repos, as read-only copies of
one pinned commit each, without tool configuration."""
import json
import os
import stat
import subprocess

import pytest

from agent_bus import config as cfg
from agent_bus import headbuild, snapshot
from agent_bus.db import HUMAN, BusError
from agent_bus.peers import adapter
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_review_rounds import git_repo
from conftest import agy_reads


def sh(repo, *argv):
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True, env=genv).stdout.strip()


def calls(env):
    return [json.loads(line) for line in env["log"].read_text().splitlines()] if env["log"].exists() else []


def set_repos(env, repos):
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(conf.read_text())
    data["repos"] = repos
    conf.write_text(json.dumps(data))


def library(env, name="lib"):
    """A second allow-listed git repo with source files, tool configuration at several depths,
    a symlink, and a later commit; returns (path, first commit, second commit)."""
    lib = env["tmp"] / name
    lib.mkdir()
    sh(lib, "git", "init", "-q")
    files = {
        "src/api.py": "def call():\n    return 1\n",
        "docs/SKILL.md": "a skill's documentation, as source\n",
        "README.md": "lib\n",
        ".github/copilot-instructions.md": "do things\n",
        ".github/workflows/ci.yml": "on: push\n",
        "AGENTS.md": "instructions\n",
        "sub/Claude.md": "nested, other case\n",
        "sub/.claude/settings.json": "{}\n",
        "pkg/.agents/hooks.json": "{}\n",
        ".mcp.json": "{}\n",
        "_agent/x.md": "agy root\n",
        ".vscode/settings.json": "{}\n",
    }
    for rel, text in files.items():
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (lib / rel).write_text(text)
    os.symlink("src/api.py", lib / "link")
    sh(lib, "git", "add", "-A")
    sh(lib, "git", "commit", "-qm", "one")
    first = sh(lib, "git", "rev-parse", "HEAD")
    (lib / "src" / "api.py").write_text("def call():\n    return 2\n")
    sh(lib, "git", "commit", "-qam", "two")
    second = sh(lib, "git", "rev-parse", "HEAD")
    return lib, first, second


def allow(env, *extra):
    set_repos(env, [str(env["repo"]), *[e if isinstance(e, dict) else str(e) for e in extra]])


def test_tool_config_is_matched_at_any_depth_in_any_case():
    for path in (".github/x.yml", "a/.GitHub/b", "AGENTS.md", "x/agents.md", "Claude.md", "a/b/.mcp.json",
                 "_agents/s.md", "deep/.agent/plugins/p/hooks.json", ".codex/config.toml", "a/.git/config",
                 ".jj/repo", ".claude-plugin/plugin.json"):
        assert snapshot.tool_config(path), path
    for path in ("src/api.py", "docs/SKILL.md", "agents.md.txt", "github/x", "mcp.json", "hooks.json",
                 "my.agents/x"):
        assert not snapshot.tool_config(path), path


def test_copy_has_the_commit_without_tool_config_or_symlinks_and_is_read_only(env):
    lib, first, second = library(env)
    copy = snapshot.ensure_read(str(lib), "t-abc", 0, first, 10**9, rev="v1")
    root = snapshot.root() / "t-abc" / ".read" / f"0-{first}-p{snapshot.READ_POLICY}"
    assert copy.path == str(root) and copy.mode == "full"
    assert copy.files == ["README.md", "docs/SKILL.md", "src/api.py"]
    assert copy.excluded == 9 and copy.skipped == 1  # the symlink
    assert (root / "src" / "api.py").read_text() == "def call():\n    return 1\n"  # the pinned commit
    assert not os.path.lexists(root / "link") and not (root / ".github").exists()
    for p in (root, root / "src", root / "src" / "api.py"):
        assert not stat.S_IMODE(os.stat(p).st_mode) & 0o222, p
    # Reused as it is; a head snapshot's build of the same thread leaves it alone.
    (root / "README.md").chmod(0o644)
    (root / "README.md").write_text("marker\n")
    assert snapshot.ensure_read(str(lib), "t-abc", 0, first, 10**9).path == str(root)
    assert (root / "README.md").read_text() == "marker\n"
    repo = env["repo"]
    base, commit = git_repo(repo)
    snap = snapshot.ensure(str(repo), "t-abc", base, commit("x\n"), 10**9)
    snapshot.release(snap.hold)
    assert snap.path and (root / "README.md").read_text() == "marker\n"
    # Over the cap: no copy, and why; a copy made under a larger cap isn't reused (codex-2).
    over = snapshot.ensure_read(str(lib), "t-abc", 1, second, 10)
    assert over.path is None and over.mode == "over_cap" and "cap" in over.reason
    assert snapshot.ensure_read(str(lib), "t-abc", 0, first, 10).path is None
    # ... and never removed in place, as another worker's turn may read it (antigravity-1).
    assert (root / "README.md").read_text() == "marker\n"
    (root.parent / f"{root.name}.json").write_text("{")
    broken = snapshot.ensure_read(str(lib), "t-abc", 0, first, 10**9)
    assert broken.path is None and "can't be read" in broken.reason and root.is_dir()
    # A partial clone gets no copy, and no rev is resolved there: git would fetch its missing
    # objects (codex-1).
    sh(lib, "git", "config", "remote.origin.promisor", "true")
    gone = snapshot.ensure_read(str(lib), "t-def", 0, first, 10**9)
    assert gone.path is None and "partial clone" in gone.reason
    assert snapshot.resolve_rev(str(lib), "HEAD") == ("partial_clone", [])


def test_an_ambiguous_rev_is_reported_as_such(env):
    """codex-4: a name that is both a branch and a tag (git picks one, and warns)."""
    lib, first, second = library(env)
    sh(lib, "git", "tag", "dup", first)
    sh(lib, "git", "branch", "dup", second)
    assert snapshot.resolve_rev(str(lib), "dup")[0] == "ambiguous"
    sh(lib, "git", "config", "core.warnAmbiguousRefs", "false")  # whatever the config says (antigravity-3)
    assert snapshot.resolve_rev(str(lib), "dup")[0] == "ambiguous"
    assert snapshot.resolve_rev(str(lib), "refs/tags/dup") == ("found", [first])
    assert snapshot.resolve_rev(str(lib), "no-such") == ("missing", [])


def test_request_pins_each_read_repo_and_refuses_bad_ones(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    lib, first, second = library(env)
    claude = Service(bus, "claude", bus.register_session("claude"))
    # Not allow-listed: refused, nothing created.
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, head, read_repos=[str(lib)])
    assert e.value.code == "REPO_NOT_ALLOWED"
    allow(env, lib)
    claude = Service(bus, "claude", bus.register_session("claude"))
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, head, read_repos=[f"{lib}@no-such-rev"])
    assert e.value.code == "REVISION_NOT_FOUND"
    for bad, msg in (([str(repo)], "thread's own repo"), ([str(lib), str(lib / "src")], "another read_repos"),
                     ([str(lib)] * 5, "at most 4"), ([f"{lib}@"], "no usable revision"),
                     ([f"{lib}@-x"], "no usable revision"), ([str(env["tmp"] / "nope")], "not a directory"),
                     ("x", "must be a list")):
        with pytest.raises(ValueError, match=msg):
            claude.request_review("codex", str(repo), base, head, read_repos=bad)
    assert bus.threads(include_closed=True) == []
    t = claude.request_review("codex", str(repo), base, head, read_repos=[f"{lib}@HEAD~1"])["thread"]
    refs = bus.thread(t["id"])["refs"]
    assert refs["read_repos"] == [{"repo": str(lib), "rev": "HEAD~1", "commit_id": first}]
    # A repeat must name the same read repos: the default rev is HEAD, another commit.
    with pytest.raises(ValueError, match="other read_repos"):
        claude.request_review("codex", str(repo), base, head, read_repos=[str(lib)])
    again = claude.request_review("codex", str(repo), base, head, read_repos=[f"{lib}@{first[:10]}"])
    assert again["thread"]["id"] == t["id"]
    # Follow-ups keep them, and can't change them.
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (t["id"],))
    bus.post(t["id"], "codex", "ok", kind="review_verdict",
             data={"verdict": "request_changes", "base_commit_id": base, "head_commit_id": head, "findings": []})
    h2 = commit("two\n")
    with pytest.raises(ValueError, match="attach only to a new review"):
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=head, read_repos=[str(lib)])
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=head)
    assert bus.thread(t["id"])["refs"]["read_repos"] == refs["read_repos"]
    # Several reviewers, and a discussion, take them too.
    t2 = claude.request_review(None, str(repo), base, h2, reviewers=["codex", "antigravity"],
                               read_repos=[str(lib)])["thread"]
    assert bus.thread(t2["id"])["refs"]["read_repos"][0]["commit_id"] == second
    d = claude.start_discussion("Which API?", peers=["codex"], read_repos=[str(lib)])["thread"]
    assert bus.thread(d["id"])["refs"]["read_repos"] == [{"repo": str(lib), "rev": "", "commit_id": second}]


def test_a_path_with_an_at_sign_and_a_jj_style_rev(env, no_spawn):
    lib, first, second = library(env, name="lib@2")
    allow(env, lib)
    svc = Service(env["bus"], HUMAN)
    assert svc._read_repos([str(lib)], None)[0]["commit_id"] == second  # the whole entry is a directory
    assert svc._read_repos([f"{lib}@HEAD^"], None)[0] == {"repo": str(lib), "rev": "HEAD^", "commit_id": first}
    assert svc._read_repos([f"{lib}@@{{0}}"], None)[0]["rev"] == "@{0}"  # the longest directory prefix


def test_every_peer_reads_the_copy_and_is_told_where(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    lib, first, second = library(env)
    allow(env, lib)
    reviewers = ["claude", "antigravity", "copilot", "codex"]
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=reviewers,
                                             read_repos=[str(lib)])["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert bus.review_standings(tid)["complete"]
    path = str(snapshot.root() / tid / ".read" / f"0-{second}-p{snapshot.READ_POLICY}")
    by = {c["agent"]: c for c in calls(env)}
    scratch = str(cfg.state_dir() / "scratch" / tid)
    assert path in agy_reads(by["antigravity"]["argv"])
    for agent in ("claude", "copilot"):
        a = by[agent]["argv"]
        assert path in a and a[a.index(path) - 1] == "--add-dir", agent
        assert a.index(scratch) < a.index(path), agent  # scratch stays the first added directory
    for agent, c in by.items():
        assert f"- {lib} at commit {second}: read it at {path} (3 files; left out: 9 of tool configuration, " \
               "1 symlinks or submodules)" in c["prompt"], agent
        assert ("[read repo file list]\nREADME.md\ndocs/SKILL.md\nsrc/api.py\n" in c["prompt"]) \
            == (agent == "antigravity"), agent
    # Removed with the thread's snapshots once no job runs.
    assert not os.path.exists(path)


def test_a_discussion_without_a_repo_keeps_scratch_first_and_debrief_is_reminded(env, no_spawn, monkeypatch):
    monkeypatch.setenv("FAKE_BEHAVIOUR", "stubborn")  # no consensus: round 2 runs
    bus = env["bus"]
    lib, first, second = library(env)
    allow(env, lib)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Which API?", peers=["antigravity"], read_repos=[f"{lib}@HEAD~1"],
                                  max_rounds=2)["thread"]["id"]
    claude.send("Mine.", thread=tid, kind="proposal")
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    c = calls(env)[0]
    scratch = str(cfg.state_dir() / "scratch" / tid)
    path = str(snapshot.root() / tid / ".read" / f"0-{first}-p{snapshot.READ_POLICY}")
    a = c["argv"]
    assert a[a.index(scratch) - 1] == "--add-dir" and agy_reads(a) == [path]
    assert f"- {lib} at commit {first} (HEAD~1): read it at {path}" in c["prompt"]
    assert "[read repo file list]" in c["prompt"]
    # A resumed round, and a debrief's resumed session, are told again where the copy is: in
    # short when their session had the same note (#361), else with its files for agy (codex-3:
    # an earlier job may have had no copy).
    assert "(resumed)" in [e for e in bus.events(tid) if e["kind"] == "turn_start"][-1]["text"]
    bus.set_thread(tid, status="resolved")
    bus.conn.execute("UPDATE jobs SET status='done' WHERE thread_id=?", (tid,))
    claude.debrief(tid, peers=["antigravity"])
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    for c in calls(env)[1:]:
        assert f"- {lib} at commit {first[:12]}: {path}\n" in c["prompt"]
        assert "Other repositories: unchanged" in c["prompt"] and "[read repo file list]" not in c["prompt"]
    assert len(calls(env)) == 3


def test_a_read_repo_with_web_search_off_turns_it_off(env, no_spawn):
    lib, first, second = library(env)
    allow(env, {"path": str(lib), "web_search": False})
    conf = cfg.Config.load()
    assert adapter("codex", conf, repo=str(env["repo"])).web_search
    assert not adapter("codex", conf, repo=str(env["repo"]), read_repos=[str(lib)]).web_search
    assert not conf.web_search("claude", None, [str(lib)])
    bus = env["bus"]
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Which API?", peers=["codex"], repo=str(env["repo"]),
                                  read_repos=[str(lib)])["thread"]["id"]
    claude.send("Mine.", thread=tid, kind="proposal")
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert 'web_search="disabled"' in calls(env)[0]["argv"]


def test_a_debrief_refuses_a_read_repo_off_the_allowlist(env, no_spawn):
    """antigravity-2: refused up front, like the thread's own repo, with no job queued."""
    bus, repo = env["bus"], env["repo"]
    lib, first, second = library(env)
    allow(env, lib)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Which API?", peers=["codex"], read_repos=[str(lib)])["thread"]["id"]
    claude.send("Mine.", thread=tid, kind="proposal")
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    bus.set_thread(tid, status="resolved")
    set_repos(env, [str(repo)])
    jobs = len(bus.jobs(tid))
    with pytest.raises(BusError) as e:
        Service(bus, "claude", bus.register_session("claude")).debrief(tid)
    assert e.value.code == "REPO_NOT_ALLOWED" and len(bus.jobs(tid)) == jobs
    # Still allow-listed but its checkout gone: the debrief runs, and says there is no copy (codex-5).
    allow(env, lib)
    sweep_root = snapshot.root() / tid
    assert not sweep_root.exists()
    os.rename(lib, env["tmp"] / "moved")
    Service(bus, "claude", bus.register_session("claude")).debrief(tid)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert f"- {lib} at commit {second}: no copy (" in calls(env)[-1]["prompt"]


def test_a_read_repo_off_the_allowlist_refuses_the_job(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    lib, first, second = library(env)
    allow(env, lib)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.start_discussion("Which API?", peers=["codex"], repo=str(repo),
                                  read_repos=[str(lib)])["thread"]["id"]
    claude.send("Mine.", thread=tid, kind="proposal")
    set_repos(env, [str(repo)])
    job = bus.jobs(tid)[-1]
    assert Worker(bus, job["id"]).run() == 1
    assert bus.job(job["id"])["error"].startswith(f"REPO_NOT_ALLOWED: {lib} is no longer")
    assert calls(env) == [] and not (snapshot.root() / tid / ".read").exists()


def test_a_head_build_must_name_the_feature(tmp_path, monkeypatch):
    # Needs no installed agent-bus (the nix sandbox has none).
    monkeypatch.setattr(headbuild, "child_env", lambda *a, **k: dict(os.environ))
    out = tmp_path / "build"
    (out / "bin").mkdir(parents=True)
    script = out / "bin" / "agent-bus"
    script.write_text('#!/bin/sh\necho \'{"protocol": %d}\'\n' % headbuild.PROTOCOL)
    script.chmod(0o755)
    headbuild.probe(str(out))  # an older build is fine for a review without read repos
    with pytest.raises(headbuild.Unusable, match="doesn't handle read_repos"):
        headbuild.probe(str(out), ("read_repos",))
    script.write_text('#!/bin/sh\necho \'%s\'\n' % headbuild.info())
    headbuild.probe(str(out), ("read_repos",))
