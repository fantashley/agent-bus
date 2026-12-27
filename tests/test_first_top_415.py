"""#415: a first pass's short block starts with the task's own details, ahead of the general
command guide (codex in t-0b83b0 and t-65daa5): the head, where the requester's focus is, the
copy and, in a line, what commands may run there."""
from agent_bus import prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_first_top_343 import block, command_turn
from test_read_repos import calls
from test_review_path_on_path_319 import host_bwrap, tools  # noqa: F401
from test_review_rounds import git_repo

FOCUS = "Check that the retry loop stops after three attempts."


def review(env, monkeypatch, reviewers, focus=FOCUS):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", ",".join(reviewers))
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=list(reviewers),
                                             focus=focus)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    return head, {c["agent"]: c for c in calls(env)}


def lines(top: str) -> list[str]:
    """The block's bullets' first lines, in order."""
    return [line for line in top.split("\n") if line.startswith("- ")]


def focus_line(label: str, where: str) -> str:
    return f'- Focus: human\'s note on what to check, under "{label}" {where}.'


def test_a_command_turn_leads_with_the_head_the_focus_the_copy_and_its_checks(env, no_spawn, monkeypatch,
                                                                              host_bwrap):  # noqa: F811
    for agent in ("codex", "claude"):
        c, p = command_turn(env, monkeypatch, agent)
        top = block(p)
        head = p[p.index("Head commit: ") + 13:][:12]
        first = lines(top)[:4]
        assert first[0] == f'- Review: the change from base to head {head} (under "=== DIFF ==="), for blocking'
        assert first[1].startswith("- Working directory: a writable copy") and first[2].startswith("- Commands:")
        # The copy's path and the commands' line are next to each other, the guide after them.
        assert top.index(c["cwd"]) < top.index("- Commands:") < top.index("- Ad hoc check:")
        brokered = prompts.FIRST_COMMANDS_BROKERED in top
        assert brokered == (agent == "claude"), agent
        if brokered:
            assert top.index(prompts.FIRST_COMMANDS_BROKERED) < top.index("- Ad hoc check:") < top.index("- How:")
        env["log"].unlink()


def test_the_focus_pointer_names_the_heading_it_is_under(env, no_spawn, monkeypatch, host_bwrap):  # noqa: F811
    from test_peer_commands import opt_in
    opt_in(env, review_path=[tools(env, name="venv-codex")])
    head, by = review(env, monkeypatch, ("codex",))
    p = by["codex"]["prompt"]
    top = block(p)
    want = focus_line("Focus from human", prompts.FOCUS_AFTER_COMMITS)
    assert lines(top)[1] == want
    # The heading is there, after the commit messages, with the focus under it.
    assert p.index("Commit messages, base..head") < p.index("\nFocus from human: ") < p.index(FOCUS)


def test_read_only_peers_get_the_focus_and_what_they_may_run_next_to_the_copy(env, no_spawn, monkeypatch):
    head, by = review(env, monkeypatch, ("codex", "antigravity", "claude", "copilot"))
    want = focus_line("Note from human when requesting this review", prompts.FOCUS_BEFORE_DIFF)
    for agent, commands in (("codex", prompts.FIRST_COMMANDS_READ_SHELL),
                            ("antigravity", prompts.FIRST_COMMANDS_READ_TOOLS),
                            ("claude", prompts.FIRST_COMMANDS_READ_TOOLS),
                            ("copilot", prompts.FIRST_COMMANDS_READ_TOOLS)):
        p = by[agent]["prompt"]
        top = block(p)
        first = lines(top)
        assert first[0].startswith(f"- Review: the change from base to head {head[:12]} "), agent
        assert first[1] == want and first[2].startswith("- Copy: the head's read-only copy"), agent
        # Right after the copy's path, ahead of the output rules and the lookups.
        assert first[3] == commands.strip(), agent
        assert top.index(by[agent]["cwd"] if agent in ("codex", "copilot") else "/snapshots/") < top.index(commands), agent
        # The note is where the pointer says, before the diff, with the focus under it.
        note = p.index("\nNote from human when requesting this review")
        assert note < p.index(FOCUS, note) < p.index("=== DIFF ===", note), agent


def test_no_focus_no_pointer(env, no_spawn, monkeypatch):
    _, by = review(env, monkeypatch, ("codex",), focus=None)
    assert "- Focus:" not in by["codex"]["prompt"]


def test_the_pointer_follows_review_notes(env):
    """Each place review_notes shows the focus in, the pointer names that heading."""
    t = {"initiator": "human"}
    fenced = prompts.as_fenced("look at x")
    cases = [  # refs, notes, focus, the label
        ({}, "", "look at x", "Note from human"),
        ({"reviewers": ["a", "b"], "opening_focus": "look at x"}, "", "look at x",
         "Note from human when requesting this review"),
        ({"reviewers": ["a", "b"], "opening_focus": "look at x"}, "an earlier verdict", "look at x",
         "Note from human when requesting this review"),
        ({}, "an earlier verdict", "look at x", "Focus from human, as last given"),
        ({}, f"a note\n{fenced}\n", "look at x", "Earlier activity on this review thread"),
        ({"last_focus": "look at y"}, "an earlier verdict", "look at x", "Focus from human, as last given"),
    ]
    for refs, notes, focus, label in cases:
        line = Worker.focus_place(t, refs, notes, focus, None)
        assert f'under "{label}" {prompts.FOCUS_BEFORE_DIFF}' in line, (refs, notes)
        assert label in Worker.review_notes(t, refs, notes, focus), (refs, notes)
    assert Worker.focus_place(t, {}, "an earlier verdict", None, None) == ""
    assert Worker.focus_place(t, {"last_focus": ""}, "", "look at x", None) == ""


def test_a_lone_focus_with_no_commit_messages_is_placed_after_the_changed_files():
    # The overview leaves the commit messages out when the log can't be read, so the pointer
    # must not send the reviewer there (codex-1 on #416).
    from agent_bus.worker import Worker
    t = {"initiator": "human"}
    assert Worker.focus_place(t, {}, "", None, "check x", logged=False) == "\n" + focus_line(
        "Focus from human", prompts.FOCUS_AFTER_FILES)
    assert Worker.focus_place(t, {}, "", None, "check x") == "\n" + focus_line("Focus from human", prompts.FOCUS_AFTER_COMMITS)
