"""#343: a first pass leads with one short block under the head commit, in the shape of a resumed
follow-up's (#339): what to review, this pass's copy (on a command turn its working directory,
which checks, PATH with a test example, and the network or run_in_copy how-line), the time
limit, progress notes and the verdict's shape (codex in t-f9b980 and t-a2c68e; t-c5ddf2).  It
replaces #265's "In short" list and #17's Commands block, so each rule is stated once."""
import json
import re
import subprocess
from pathlib import Path

from agent_bus import headprompts, peers, prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import verdict_skeleton

from test_claude_commands_17 import offline, run_review
from test_peer_commands import opt_in
from test_read_repos import calls
from test_review_path_on_path_319 import host_bwrap, tools  # noqa: F401
from test_review_rounds import git_repo, run_job


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def block(p: str) -> str:
    return p[p.index("\nThis pass, in short:\n"):p.index("Severity, and what blocks approval:")]


def rules(p: str) -> str:
    return p[p.index("Rules:"):p.index("Repository:")]


BAN = "- Your verdict is posted for you. Do not call agent-bus tools yourself."
ORDER = ["- Review: the change", "- Working directory: a writable copy", "- Commands: only targeted checks",
         "- Output:", "- PATH:", "- Network:", "- Time: about", "- Progress:", "- Verdict: end your reply"]


def command_turn(env, monkeypatch, agent):
    opt_in(env, review_path=[tools(env, name=f"venv-{agent}")])
    if agent != "codex":
        offline(env, who=agent)
        cls = peers.ClaudeAdapter if agent == "claude" else peers.AntigravityAdapter
        monkeypatch.setattr(cls, "commands_unavailable", lambda self: None)
    _, by = run_review(env, monkeypatch, reviewers=(agent,))
    c = by[agent]
    return c, c.get("prompt") or c["argv"][-1]


COPY_HOLDS = "(its files at the same relative paths, with no untracked or ignored files)"


def check_once(p: str) -> None:
    """Every rule of the old Commands block and "In short" list, once."""
    f = flat(p)
    for gone in ("\nIn short:\n", "\nCommands: your working directory", "Copy of the head:", "time limit"):
        assert gone not in p, gone
    for once in ("never the whole test suite or `nix flake check`", "a quick build of one target",
                 "Progress: <what is done>; <what is left>", "the live checkout, which is not in your workspace",
                 "your verdict is on the head as committed", "skip style nits unless asked",
                 "no untracked or ignored files", "nothing to clean up"):
        assert f.count(once) == 1, once
    assert "whole test suite" not in rules(p)


def test_codex_leads_with_the_head_its_copy_and_its_checks(env, no_spawn, monkeypatch, host_bwrap):  # noqa: F811
    c, p = command_turn(env, monkeypatch, "codex")
    top = block(p)
    assert p.index("Head commit:") < p.index("\nThis pass, in short:\n")
    assert [top.index(s) for s in ORDER] == sorted(top.index(s) for s in ORDER)
    assert f"\n  {c['cwd']}\n" in top and "e.g. `pytest -q tests/test_x.py`" in top
    assert prompts.FIRST_OUTPUT.format(file="<path>") in top and "- How:" not in top
    assert "  " + verdict_skeleton([]) + "\n" in top
    check_once(p)
    # The Rules point at the block, after the plain ban on agent-bus tools, which has no exception
    # here.  Since #353 nothing after the block describes the copy again (codex in t-236a55,
    # t-a634de, t-a5672c): no head id, path or output rule, and no rm -f aside.
    assert BAN + "\n- " + prompts.ACCESS_COMMANDS + "\n" in rules(p) and prompts.ACCESS_BROKER not in p
    assert "run_in_copy" not in p and "rm -f" not in p and "(Commands, above)" not in p
    after = p[p.index("Severity, and what blocks approval:"):]
    assert c["cwd"] not in after and "Reading the pinned head" not in after and "loses its" not in after
    # The one lookup outside the copy is in the block too, right after the copy's lines and before
    # the time (#393: codex in t-7893e8 found the copy and the lookup in several places).
    assert prompts.FIRST_HISTORY.format(commands="").strip() in top and "git -C" not in after
    assert top.index("- Network:") < top.index("- Other commits, only if") < top.index("- Time: about")
    assert p.count("git -C") == 1


def test_a_brokered_turn_has_its_how_line_and_may_call_run_in_copy(env, no_spawn, monkeypatch, host_bwrap):  # noqa: F811
    for agent in ("antigravity", "claude"):
        c, p = command_turn(env, monkeypatch, agent)
        top = block(p)
        plain = [x for x in ORDER if x != "- Output:"]  # no shell of its own
        order = plain[:4] + ["- How: with agent-bus's run_in_copy tool"] + plain[4:]
        assert [top.index(s) for s in order] == sorted(top.index(s) for s in order), agent
        assert prompts.BROKER_HOW[agent] in top and "- Network: none." in top
        assert "- Output:" not in top  # no shell of its own
        check_once(p)
        # Nothing after the block describes the copy again (#353).
        assert c["cwd"] not in p[p.index("Severity, and what blocks approval:"):] and "Reading the pinned head" not in p
        # The one exception to "Do not call agent-bus tools yourself" (codex in t-c5ddf2), right
        # after it, so no line of the Rules bans run_in_copy unqualified (codex-1 of t-8b7bf0).
        assert (BAN + "\n- " + prompts.ACCESS_COMMANDS + prompts.ACCESS_BROKER + "\n") in rules(p), agent
        assert rules(p).count("agent-bus tools yourself") == 2, agent
        assert "rm -f" not in p and "git -C" not in p
        env["log"].unlink()


def test_a_read_only_turn_has_its_copy_and_no_command_limits(env, no_spawn, monkeypatch):
    _, by = run_review(env, monkeypatch, reviewers=("codex", "antigravity"))
    for agent, where in (("codex", prompts.FIRST_WHERE_CWD), ("antigravity", prompts.FIRST_WHERE_PATHS)):
        p = by[agent]["prompt"]
        top = block(p)
        assert flat(f"\n- Copy: the head's read-only copy {COPY_HOLDS}{where}:\n") in flat(top), agent
        assert ("- Output:" in top) == (agent == "codex")
        # The copy is described once (#353): its path isn't repeated after the block.
        assert p.count(by[agent]["cwd"] if agent == "codex" else "/snapshots/") == 1, agent
        assert "targeted checks" not in p and "Working directory:" not in top
        assert BAN + "\n- " + prompts.ACCESS_READ_ONLY in rules(p) and "Copy of the head:" not in p


def config(env, **kw):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **kw}))


def one_pass(env, monkeypatch, agent="codex"):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", agent)
    tid = Service(bus, HUMAN).request_review(agent, str(repo), base, head)["thread"]["id"]
    run_job(bus, tid)
    return calls(env)[-1]["prompt"]


def test_with_no_copy_the_block_says_where_reading_is_explained(env, no_spawn, monkeypatch):
    config(env, max_snapshot_bytes=0)
    top = block(one_pass(env, monkeypatch))
    assert prompts.FIRST_COPY_NONE.format(commands=prompts.FIRST_COMMANDS_READ_SHELL,
                                          output=prompts.FIRST_OUTPUT.format(file="<file>")) in top and "- Copy:" not in top


def test_a_partial_copy_is_marked_as_such(env, no_spawn, monkeypatch):
    repo = env["repo"]
    _, commit = git_repo(repo)
    (repo / "big").mkdir()
    (repo / "big" / "blob.bin").write_bytes(b"x" * 5000)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    base = commit("mid\n")  # the big file is in the base: the change is small, the tree over the cap
    head = commit("one\n")
    config(env, max_snapshot_bytes=1000)
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    tid = Service(env["bus"], HUMAN).request_review("codex", str(repo), base, head)["thread"]["id"]
    run_job(env["bus"], tid)
    p = calls(env)[-1]["prompt"]
    # A partial copy keeps the turn in the checkout: read by absolute path, see the reading notes.
    assert f"- Copy: the head's read-only copy {COPY_HOLDS}{prompts.FIRST_PARTIAL}{prompts.FIRST_WHERE_PATHS}:" \
        in flat(block(p))
    # Files outside it are read at the head: the whole git recipe stays (#353).
    assert "The copy is partial" in p and "For history and the other pinned commits:" in p and "git -C" in p


def test_the_block_is_installed_only_and_the_heads_templates_still_load():
    names = [n for n in vars(prompts) if (n.startswith("FIRST_") and n != "FIRST_PASS") or n in ("ACCESS_BROKER", "SHORT_EARLIER")]
    assert names and not set(names) & set(headprompts.NAMES)
    # REVIEW, which a head may supply, takes the block in a value: its fields are unchanged.
    assert set(headprompts.fields(prompts.REVIEW)) >= {"prev", "team", "access", "time_limit"}
    loaded = headprompts.parse(Path(prompts.__file__).read_text())
    assert set(loaded) == set(headprompts.NAMES)
