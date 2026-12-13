"""#334: a launch's fingerprint describes the peer's launch, never the agent-bus process computing it.
An agent-bus build's Nix wrapper puts its own store directories (its bin, its Python's, its
dependencies') first on PATH and git's and jj's after the caller's, and the commands' PATH ends with
that PATH; so evidence from `doctor --live` under one build never matched a turn another build
launched (a self-hosted review on the head's build, an MCP server on an older one)."""
import json
import os

import pytest

from agent_bus import config as cfg
from agent_bus import isolation
from agent_bus.peers import adapter
from conftest import pass_isolation

from test_isolation_gate_32 import sign_in
from test_peer_commands import opt_in, run_review
from test_review_path_on_path_319 import elf, host_bwrap, policy_path, tools  # noqa: F401 (fixture)


@pytest.fixture
def builds(env, monkeypatch, host_bwrap):
    """Switches the worker's PATH to the one a given agent-bus build's wrapper gives it."""
    caller = os.environ["PATH"]

    def use(tag: str, caller_extra: str = "") -> str:
        store = env["tmp"] / "nix" / "store"
        wrapper = [str(store / f"{tag}-agent-bus-0.5.0" / "bin"), str(store / f"{tag}-python3-3.14.10" / "bin"),
                   str(store / f"{tag}-python3.14-mcp-2.3.0" / "bin")]
        suffix = [str(store / f"{tag}-git-2.56.1" / "bin"), str(store / f"{tag}-jujutsu-0.48.0" / "bin")]
        path = os.pathsep.join(wrapper + ([caller_extra] if caller_extra else []) + [caller] + suffix)
        monkeypatch.setenv("PATH", path)
        return str(store / f"{tag}-agent-bus-0.5.0")
    return use


def describe(env, repo, dirs, mode="commands"):
    """(fingerprint, descriptor, the commands' PATH) of a launch in ``repo`` with ``dirs`` first."""
    ad = adapter("codex", cfg.Config.load(), repo=repo)
    path = ad.commands_path(dirs) if mode == "commands" else None
    desc, problems = isolation.describe(env["bus"], ad, mode, repo, repo, path, dirs)
    assert not problems, problems
    return isolation.fingerprint(desc), desc, path


def test_two_agent_bus_builds_compute_the_same_fingerprint(env, gated, builds):
    sign_in(env)
    repo, d = str(env["repo"]), os.path.realpath(tools(env))
    a = builds("aaaa")
    fp_a, desc_a, path_a = describe(env, repo, [d])
    b = builds("bbbb", caller_extra="/run/other-client/bin")  # another build, started by another client
    fp_b, desc_b, path_b = describe(env, repo, [d])
    # The PATHs the commands get do differ, by the computing build's directories and its caller's.
    assert a in path_a and b in path_b and path_a != path_b
    assert fp_a == fp_b and desc_a == desc_b
    assert a not in json.dumps(desc_a) and b not in json.dumps(desc_b)
    # What does count: the pinned bwrap's directory, then the review_path directories.
    guard = path_a.split(os.pathsep)[0]
    assert desc_a["commands_path"] == {"guard": guard, "review_path": [d]} and desc_a["sandbox_launcher"]["sha256"]
    read_only_b = describe(env, repo, [d], mode="read-only")[0]
    builds("aaaa")
    assert describe(env, repo, [d], mode="read-only")[0] == read_only_b


def test_a_real_change_still_changes_the_fingerprint(env, gated, builds):
    sign_in(env)
    repo, d = str(env["repo"]), os.path.realpath(tools(env))
    builds("aaaa")
    base = describe(env, repo, [d])[0]
    other = os.path.realpath(tools(env, name="other"))
    builds("bbbb")
    assert describe(env, repo, [other])[0] != base  # another review_path
    assert describe(env, repo, [d, other])[0] != base  # one more directory
    script = env["tmp"] / "bin" / "fake-codex"
    script.write_text(script.read_text() + "# rebuilt\n")
    rebuilt = describe(env, repo, [d])
    assert rebuilt[0] != base and rebuilt[1]["executable"]["sha256"]  # another codex binary


def test_another_system_bwrap_still_changes_it(env, gated, builds, monkeypatch):
    # The guard holds a copy of the bwrap agent-bus picks: another one is another launch.
    sign_in(env)
    repo, d = str(env["repo"]), os.path.realpath(tools(env))
    builds("aaaa")
    base = describe(env, repo, [d])[0]
    other = env["tmp"] / "other-bwrap" / "bwrap"
    elf(other)
    other.write_bytes(other.read_bytes() + b"other")
    monkeypatch.setenv("PATH", f"{other.parent}{os.pathsep}{os.environ['PATH']}")
    assert describe(env, repo, [d])[0] == base  # one on the PATH is never the one (#378)
    from agent_bus import launcher
    monkeypatch.setattr(launcher, "FIXED", (str(other),))
    assert describe(env, repo, [d])[0] != base


def test_a_path_not_made_from_its_directories_counts_whole(env):
    ad = adapter("codex", cfg.Config.load())
    cli = list(dict.fromkeys(ad.cli_path()))
    assert isolation.commands_path_key(ad, None, ["/d"]) is None
    assert isolation.commands_path_key(ad, "/a", ["/d"]) == "/a"
    made = os.pathsep.join(["/g", "/d", *cli])
    assert isolation.commands_path_key(ad, made, ["/d"]) == {"guard": "/g", "review_path": ["/d"]}
    assert isolation.commands_path_key(ad, made, ["/e"]) == made  # not these directories'
    assert isolation.commands_path_key(ad, os.pathsep.join(["/g", "/d", "/x", *cli]), ["/d"]) != {
        "guard": "/g", "review_path": ["/d"]}


def test_a_review_dir_already_first_on_the_callers_path_still_counts(env, gated, builds, monkeypatch):
    # codex-1 on #335: a review_path directory the caller already has first on its PATH (doctor run
    # from a shell with the tools on PATH) is the same launch as a wrapped worker's, and still counts.
    sign_in(env)
    repo, d = str(env["repo"]), os.path.realpath(tools(env))
    other = os.path.realpath(tools(env, name="other"))
    builds("aaaa")
    wrapped = describe(env, repo, [d])
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ['PATH']}")
    first = describe(env, repo, [d])
    assert first[0] == wrapped[0] and first[1]["commands_path"]["review_path"] == [d]
    # And two configurations each already first on their caller's PATH stay apart.
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    assert describe(env, repo, [other])[0] != first[0]


def test_old_evidence_stops_counting(env):
    # The formula changed (#334): every earlier check is of another revision.
    assert isolation.CHECK_RECIPE == "5"


def test_evidence_from_one_build_lets_another_builds_review_run(env, no_spawn, gated, monkeypatch, builds):
    """`doctor --live` under the installed build, the review's command turns under the head's."""
    d = tools(env)
    opt_in(env, review_path=[d])
    repo = str(env["repo"])
    builds("installed")
    dirs = [os.path.realpath(d)]
    fp = pass_isolation(env, mode="commands", repo=repo, dirs=dirs,
                        path=adapter("codex", cfg.Config.load(), repo=repo).commands_path(dirs))
    head = builds("head")
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    path = policy_path(by["codex"]["argv"])
    assert path and head in path and "installed" not in path  # it ran, under the head's build
    assert by["codex"]["cwd_writable"]
    assert describe(env, repo, [os.path.realpath(d)])[0] == fp
    ends = [e["text"] for e in env["bus"].events(tid, agent="codex") if e["kind"] == "turn_end"]
    assert ends and not any("ISOLATION_UNVERIFIED" in t for t in ends)
