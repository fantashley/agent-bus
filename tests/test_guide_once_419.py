"""#419: a first pass's command and sandbox guide states each rule once (codex in t-1b7f37 and
t-1d4f68): the Rules' access line points at the short block rather than restating its Copy and
Commands lines, a check that can't run here has one fallback (the PATH line's), the run_in_copy
How line doesn't repeat the Commands line or agy's preamble, and the Other commits lookup doesn't
repeat where the head is read."""
import re

from agent_bus import prompts

from test_first_top_343 import block, command_turn, rules
from test_first_top_415 import review
from test_remote_18 import calls as remote_calls, far, run_job  # noqa: F401
from test_remote_reviews_18 import change, review as remote_review  # noqa: F401
from test_review_path_on_path_319 import host_bwrap, tools  # noqa: F401


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_a_command_turn_states_each_sandbox_rule_once(env, no_spawn, monkeypatch, host_bwrap):  # noqa: F811
    for agent in ("codex", "claude", "antigravity"):
        c, p = command_turn(env, monkeypatch, agent)
        f, top = flat(p), block(p)
        # One fallback for a check that can't run here, whatever stops it.
        assert f.count("say what you couldn't run") == 1 and "say what couldn't run" not in f, agent
        assert "check with an ad hoc script or by reading the test" in flat(top), agent
        # Where commands run: the block's Commands line; the Rules keep the sandbox rule and point there.
        assert f.count("only targeted checks there") == 1 and "only in this pass's copy" not in f, agent
        assert f.count("Nothing outside this pass's copy is writable") == 1, agent
        assert "- " + prompts.ACCESS_COMMANDS in rules(p), agent
        assert "read and check the head itself in the copy" not in f, agent
        if agent == "codex":
            assert "run_in_copy" not in p, agent
            continue
        # run_in_copy: the Commands line says the commands run through it, the How line how to
        # call it, and the Rules that it is the one agent-bus tool allowed.
        assert f.count("Run them with run_in_copy (How, below).") == 1, agent
        assert "with agent-bus's run_in_copy tool" not in flat(top) and "Your commands run through" not in f, agent
        assert flat(prompts.ACCESS_BROKER).strip() in flat(rules(p)), agent
        how = top[top.index("- How: "):top.index("- Network:")]
        assert "run_in_copy" in how and "terminal" not in how, agent
        if agent == "antigravity":
            # Its preamble says the terminal is denied and to run commands with run_in_copy.
            assert f.count("(run_command) and file edits are denied here") == 1 and f.count("denied") == 1
        env["log"].unlink()


def test_a_read_only_turn_points_at_the_block_and_gets_no_command_guide(env, no_spawn, monkeypatch):
    _, by = review(env, monkeypatch, ("codex", "antigravity", "claude", "copilot"))
    for agent, c in by.items():
        p = c["prompt"]
        f, top = flat(p), block(p)
        assert "- " + prompts.ACCESS_READ_ONLY + "\n" in rules(p), agent
        # The Commands line alone says what may not run; the copy, not the repository, is read.
        assert f.count("no builds, tests or edits") == 1, agent
        assert "Do not edit files" not in f and "read files in the repository" not in f, agent
        # No command-turn material it can't use.
        for gone in ("- Working directory:", "- Ad hoc check:", "- PATH:", "- Network:", "- How:", "targeted checks"):
            assert gone not in p, (agent, gone)
        assert "read and check the head itself in the copy" not in f, agent
        assert ("- Other commits, only if" in top) == (agent == "codex"), agent


def test_a_remote_turn_points_at_the_block_too(env, far, change, no_spawn):  # noqa: F811
    assert prompts.ACCESS_REMOTE == prompts.ACCESS_READ_ONLY
    far["set"](FAKE_APPROVE="codex")
    tid = remote_review(env, change, focus="check the answer")
    run_job(env["bus"], tid)
    p = remote_calls(far["log"], "codex")[-1]["prompt"]
    f = flat(p)
    assert "- " + prompts.ACCESS_REMOTE + "\n" in rules(p)
    # Once each: where the head's files are, that nothing may be built, and that there is no history.
    assert f.count("head/ in your working directory") == 1 and f.count("no builds, tests or edits") == 1
    assert f.count("git and jj have nothing to read") == 1 and f.count("none can be read on this machine") == 1
    assert "Do not edit files" not in f
