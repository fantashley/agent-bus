"""#307: a repo's ``review_path`` names directories, set up by the owner (a venv's bin, a
toolchain, a Nix package's bin), that a review turn running commands (#17) puts first on PATH.
agent-bus builds and installs nothing, and the CLI's own environment (where codex looks up its
sandbox launcher) is unchanged.  Since #319 they are on the commands' PATH behind a pinned bwrap
(test_review_path_on_path_319.py); the tests here are of the prefix a turn gets where Codex uses
no bwrap (``no_pin``: macOS)."""
import errno
import json
import os
import re

import pytest

from agent_bus import config as cfg
from agent_bus import headbuild, peers, prompts, snapshot
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker, path_prefix

from test_peer_commands import flag_values, opt_in, run_review
from test_read_repos import calls, set_repos
from test_review_rounds import git_repo


@pytest.fixture
def no_pin(monkeypatch):
    """Where Codex sandboxes commands without bwrap (macOS), nothing is pinned on their PATH:
    codex's turn gets the prompt's prefix (#307)."""
    from agent_bus import launcher
    monkeypatch.setattr(launcher, "supported", lambda: False)


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def tools_dir(env, name="venv"):
    d = env["tmp"] / name / "bin"
    d.mkdir(parents=True)
    return str(d)


def test_review_path_is_off_by_default_and_needs_peer_commands(env):
    repo, d = str(env["repo"]), tools_dir(env)
    assert cfg.Config.load().review_path(repo) == [] and not cfg.Config.load().uses_review_path()
    set_repos(env, [{"path": repo, "review_path": [d]}])  # no peer_commands: no commands, no PATH
    assert cfg.Config.load().review_path(repo) == [] and cfg.Config.load().uses_review_path()
    opt_in(env, review_path=[d])
    assert cfg.Config.load().review_path(repo) == [d]


def test_the_most_specific_entry_wins_and_an_empty_list_clears(env, monkeypatch):
    repo, d, e = str(env["repo"]), tools_dir(env), tools_dir(env, "other")
    parent = {"path": str(env["tmp"]), "peer_commands": True, "review_path": [d]}
    set_repos(env, [{"path": repo, "review_path": [e]}, parent])
    assert cfg.Config.load().review_path(repo) == [e]
    set_repos(env, [parent, {"path": repo, "review_path": []}])
    assert cfg.Config.load().review_path(repo) == []
    set_repos(env, [parent, repo])  # a plain entry doesn't clear it
    assert cfg.Config.load().review_path(repo) == [d]
    monkeypatch.setenv("HOME", str(env["tmp"]))
    set_repos(env, [{"path": repo, "peer_commands": True, "review_path": ["~/venv/bin"]}])
    assert cfg.Config.load().review_path(repo) == [d]  # ~ expanded


@pytest.mark.parametrize("value, message", [
    ("/abs/bin", "must be a list"),
    (["relative/bin"], "must be an absolute path"),
    ([""], "non-empty string"),
    ([3], "non-empty string"),
    (["/a:/b"], "may not contain"),
    (["/a\nb"], "may not contain"),
    ([f"/d{i}" for i in range(cfg.REVIEW_PATH_MAX_DIRS + 1)], "more than"),
    (["/" + "x" * cfg.REVIEW_PATH_MAX_CHARS], "characters in all"),
])
def test_a_malformed_review_path_is_refused_when_the_config_loads(env, value, message):
    set_repos(env, [{"path": str(env["repo"]), "peer_commands": True, "review_path": value}])
    with pytest.raises(ValueError, match=message):
        cfg.Config.load()


def test_a_command_turn_gets_the_prefix_and_the_cli_its_own_path(env, no_spawn, monkeypatch, no_pin):
    d = tools_dir(env)
    opt_in(env, review_path=[d])
    monkeypatch.setenv("FAKE_LOG_ENV", "PATH")
    tid, by = run_review(env, monkeypatch)
    codex, claude = by["codex"], by["claude"]
    prefix = path_prefix([os.path.realpath(d)])
    block = prompts.FIRST_COPY_COMMANDS.format(brokered="", path=codex["cwd"], network=prompts.PEER_COMMANDS_NET,
                                               adhoc=prompts.FIRST_ADHOC.format(rm=prompts.ADHOC_NO_RM),
                                               output=prompts.FIRST_OUTPUT.format(file="<path>"),
                                               tools=prompts.COMMANDS_TOOLS_PREFIX.format(prefix=prefix))
    assert block in codex["prompt"] and prompts.COMMANDS_TOOLS_NONE not in codex["prompt"]
    assert "never the whole test suite" in flat(codex["prompt"])  # still targeted checks only
    # Not in the CLI's environment, nor in the commands' environment policy: only the prompt.
    assert "PATH=" not in " ".join(codex["argv"]) and d not in " ".join(codex["argv"]) and d not in json.dumps(codex["env"])
    # A read-only reviewer is told nothing about it.
    assert d not in claude["prompt"] and "test tools" not in claude["prompt"]
    events = [e["text"] for e in env["bus"].events(tid, kind="review_path")]
    assert events == [f"reviewers' PATH prefix: {os.path.realpath(d)}"]


def test_unusable_directories_are_left_out_with_an_event(env, no_spawn, monkeypatch, no_pin):
    good = tools_dir(env)
    ssh = env["tmp"] / "home" / ".ssh"
    ssh.mkdir(parents=True)
    state = snapshot.work_root()
    state.mkdir(parents=True, exist_ok=True)
    opt_in(env, review_path=[str(env["tmp"] / "missing"), str(ssh), str(state), good])
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    prompt = by["codex"]["prompt"]
    assert path_prefix([os.path.realpath(good)]) in prompt
    assert str(ssh) not in prompt and str(env["tmp"] / "missing") not in prompt
    events = [e["text"] for e in env["bus"].events(tid, kind="review_path")]
    assert len(events) == 2 and events[1].startswith("reviewers' PATH prefix")
    assert "missing is not a directory" in events[0] and str(ssh) + " is unreadable to commands" in events[0]
    assert str(state) + " is unreadable to commands" in events[0]


def test_with_no_usable_directory_the_turn_is_told_tools_may_be_missing(env, no_spawn, monkeypatch):
    opt_in(env, review_path=[str(env["tmp"] / "missing")])
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert prompts.COMMANDS_TOOLS_NONE in by["codex"]["prompt"] and " PATH=" not in by["codex"]["prompt"]


def test_a_resumed_pass_gets_the_prefix_in_short(env, no_spawn, monkeypatch, no_pin):
    d = tools_dir(env)
    opt_in(env, review_path=[d])
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    c = calls(env)[-1]
    assert "resume" in c["argv"]
    brief = prompts.FOLLOWUP_COPY_COMMANDS.format(path=c["cwd"],
        network=prompts.PEER_COMMANDS_NET_BRIEF,
        tools=prompts.COMMANDS_TOOLS_PREFIX_BRIEF.format(prefix=path_prefix([os.path.realpath(d)])))
    assert brief in c["prompt"] and prompts.COMMANDS_TOOLS_NONE_BRIEF not in c["prompt"]


def test_the_prefix_quotes_each_directory():
    assert path_prefix(["/a/bin"]) == 'PATH=/a/bin:"$PATH"'
    assert path_prefix(["/a b/bin", "/c'd/bin"]) == "PATH='/a b/bin':'/c'\"'\"'d/bin':\"$PATH\""


def test_the_prompts_still_forbid_the_whole_suite():
    for text in (prompts.FIRST_COPY_COMMANDS, prompts.COMMANDS_BLOCK_BRIEF):
        assert "whole test suite" in flat(text)
    assert "{tools}" in prompts.FIRST_COPY_COMMANDS and "{tools}" in prompts.COMMANDS_BLOCK_BRIEF
    assert "{prefix}" in prompts.COMMANDS_TOOLS_PREFIX and "{prefix}" in prompts.COMMANDS_TOOLS_PREFIX_BRIEF


def test_a_head_build_must_name_review_path_when_config_uses_it(tmp_path, monkeypatch):
    monkeypatch.setattr(headbuild, "child_env", lambda *a, **k: dict(os.environ))
    out = tmp_path / "build"
    (out / "bin").mkdir(parents=True)
    script = out / "bin" / "agent-bus"
    script.write_text('#!/bin/sh\necho \'{"protocol": %d, "features": ["peer_commands"]}\'\n' % headbuild.PROTOCOL)
    script.chmod(0o755)
    with pytest.raises(headbuild.Unusable, match="review_path"):
        headbuild.probe(str(out), ("review_path",))
    assert "review_path" in headbuild.FEATURES


def test_a_directory_inside_another_participants_codex_home_is_left_out(env, no_spawn, monkeypatch, no_pin):
    # The turn's masks cover every participant's codex_home (CodexAdapter.other_envs), so the
    # prefix leaves out a directory there, and one reached by a symlink into it (codex-1).
    home = env["tmp"] / "codex-work"
    (home / "bin").mkdir(parents=True)
    link = env["tmp"] / "linked-bin"
    link.symlink_to(home / "bin")
    good = tools_dir(env)
    conf = env["tmp"] / "config" / "agent-bus" / "config.json"
    data = json.loads(conf.read_text())
    data["participants"] = {"codex-work": {"harness": "codex", "codex_home": str(home), "account": "work"}}
    conf.write_text(json.dumps(data))
    opt_in(env, review_path=[str(home / "bin"), str(link), good])
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert path_prefix([os.path.realpath(good)]) in by["codex"]["prompt"] and str(home) not in by["codex"]["prompt"]
    skipped = [e["text"] for e in env["bus"].events(tid, kind="review_path")][0]
    assert f"{home / 'bin'} is unreadable to commands" in skipped and f"{link} is unreadable to commands" in skipped


def test_a_symlink_to_a_directory_with_a_control_character_is_left_out(env, no_spawn, monkeypatch):
    odd = env["tmp"] / "odd\nname"
    odd.mkdir()
    link = env["tmp"] / "tools"
    link.symlink_to(odd)
    opt_in(env, review_path=[str(link)])
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert "odd" not in by["codex"]["prompt"] and prompts.COMMANDS_TOOLS_NONE in by["codex"]["prompt"]
    skipped = [e["text"] for e in env["bus"].events(tid, kind="review_path")]
    assert skipped == [f"left out of the reviewers' PATH prefix: {link} has the PATH separator or a control "
                       "character in its real location"]


def test_a_symlink_to_a_directory_whose_name_is_not_utf8_is_left_out(env, no_spawn, monkeypatch):
    # Its real location comes back from os with surrogate escapes, which pass the other checks
    # but which SQLite can't encode when the event is recorded (codex's low finding on #308).
    odd = os.path.join(os.fsencode(env["tmp"]), b"odd\xffname")
    try:
        os.mkdir(odd)
    except OSError as e:
        if e.errno != errno.EILSEQ:
            raise
        pytest.skip("this filesystem takes only UTF-8 names (APFS), so no directory has such a location")
    link = env["tmp"] / "tools"
    link.symlink_to(os.fsdecode(odd))
    opt_in(env, review_path=[str(link)])
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert "odd" not in by["codex"]["prompt"] and prompts.COMMANDS_TOOLS_NONE in by["codex"]["prompt"]
    skipped = [e["text"] for e in env["bus"].events(tid, kind="review_path")]
    assert skipped == [f"left out of the reviewers' PATH prefix: {link} has bytes that aren't UTF-8 in its real "
                       "location"]


def test_a_skipped_directory_s_own_odd_bytes_are_escaped_in_the_event(env, no_spawn, monkeypatch):
    odd = os.fsdecode(os.path.join(os.fsencode(env["tmp"]), b"gone\xff"))  # missing, and not UTF-8
    monkeypatch.setattr(cfg.Config, "review_path", lambda self, repo: [odd])
    opt_in(env)
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    skipped = [e["text"] for e in env["bus"].events(tid, kind="review_path")]
    assert skipped == [f"left out of the reviewers' PATH prefix: {env['tmp']}/gone\\xff is not a directory"]
