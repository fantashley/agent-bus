"""#339: a resumed follow-up leads with one short block (this pass's copy, its commands' limits,
PATH and network, the time limit and the verdict's shape), the rules its session had on its first
pass cut to one pointer line after the diff (t-dc771b); and the lead's verdict example shows a
still_blocking entry with its text and line updated (codex in t-457ead and t-cff1bc)."""
import json

from agent_bus import headprompts, peers, prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service

from test_agy_commands_17 import offline
from test_papercuts_304 import _three_passes
from test_peer_commands import opt_in
from test_read_repos import calls
from test_review_rounds import git_repo, run_job

HIGH = json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."},
    {"file": "a.txt", "line": 2, "severity": "medium", "comment": "Also wrong."}]})


def two_passes(env, monkeypatch, agent="codex", reply=HIGH):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv(f"FAKE_REPLY_{agent.upper()}", reply)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review(agent, str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]["prompt"]
    h2 = commit("two\n")
    claude.request_review(agent, str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    return first, calls(env)[-1], base, h2


def split(p: str) -> tuple[str, str]:
    """The prompt before the open findings (or the diff, with none), and after the diff."""
    head = p.index("Your open blocking findings") if "Your open blocking findings" in p else p.index("```diff")
    return p[:head], p[p.index("```diff"):]


def test_the_short_block_holds_the_copy_commands_time_and_verdict(env, no_spawn, monkeypatch):
    opt_in(env)
    first, c, base, h2 = two_passes(env, monkeypatch)
    p = c["prompt"]
    top, tail = split(p)
    order = ["has a new head:", "This pass, in short (everything else is as on your first pass):",
             "- Working directory: this pass's writable copy", c["cwd"], "- Commands: only targeted checks",
             "- PATH:", "- Network:", "- Time: about", "- Verdict: one JSON object at the end"]
    assert [top.index(s) for s in order] == sorted(top.index(s) for s in order)
    assert 'its rules\n  and an example are in the checklist at the end' in top
    # Nothing of it is repeated after the diff; the first pass's rules are one pointer line.
    for gone in ("- PATH:", "- Network:", "Time limit:", "Commands for this pass", "whole test suite"):
        assert gone not in tail, gone
    # Its first pass had a full copy, so the one lookup (#356).
    pointer = prompts.HISTORY_POINTER_LOOKUP.format(
        base=base, how=prompts.HISTORY_LOOKUP_KNOWN.format(tools="git"))
    assert pointer in tail and pointer.strip().count("\n") == 1
    # A fresh session's prompt keeps the full rules.
    # Since #353 with the one history lookup it points at, and the output rule in the short block.
    assert prompts.FIRST_HISTORY.format(commands="") in first and "everything else is as on" not in first
    assert prompts.FIRST_OUTPUT.format(file="<path>") in first


def test_the_checklist_shows_a_still_blocking_entry_with_its_text_and_line(env, no_spawn, monkeypatch):
    _, c, _, _ = two_passes(env, monkeypatch)
    p = c["prompt"]
    lead = p[p.index("Before your verdict:"):]  # since #371 at the end, not in the lead
    # One example (#361): the first fixed, the last still blocking with its text and line.
    line = lead.split("For example, with codex-2 still blocking:\n", 1)[1].split("\n", 1)[0]
    example = json.loads(line)
    assert example["verdict"] == "request_changes" and example["findings"] == []
    fixed, entry = example["earlier"]
    assert fixed == {"id": "codex-1", "status": "fixed", "note": "How it was fixed."}
    assert entry["id"] == "codex-2" and entry["status"] == "still_blocking"
    assert {"note", "comment", "line"} <= set(entry) and "severity" not in entry
    assert "For example, with codex-2 still blocking" in lead


def test_with_no_open_findings_the_verdict_line_leaves_out_earlier(env, no_spawn, monkeypatch):
    _, c, _, _ = two_passes(env, monkeypatch, reply=json.dumps({"verdict": "approve", "summary": "s",
                                                                 "findings": []}))
    top, _ = split(c["prompt"])
    assert prompts.FOLLOWUP_VERDICT_NONE_OPEN in top and "example" not in top
    # A read-only copy: its path, and that the earlier pass's is gone, in the block.
    assert "- Copy: its read-only copy (exactly head" in top
    assert "The copy from your earlier pass was deleted" in top


def no_copy(env):
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "max_snapshot_bytes": 0}))


def test_with_no_copy_the_block_says_how_to_read_the_head(env, no_spawn, monkeypatch):
    no_copy(env)
    _, c, _, _ = two_passes(env, monkeypatch)
    top, tail = split(c["prompt"])
    assert prompts.FOLLOWUP_COPY_NONE in top
    # The note it points at, after the diff, with the stale-path warning.
    assert "Reading the pinned head" in tail and prompts.SNAPSHOT_GONE in tail


def test_with_no_copy_a_reviewer_without_a_shell_is_given_no_method_it_lacks(env, no_spawn, monkeypatch):
    """codex-1 of t-9c5e65: Antigravity can't read the head by its ids; its note says the diff."""
    no_copy(env)
    _, c, _, _ = two_passes(env, monkeypatch, agent="antigravity")
    p = c["argv"][-1]
    top, tail = split(p[p.index("The change you reviewed earlier"):])
    assert prompts.FOLLOWUP_COPY_NONE in top and "pinned ids" not in top
    assert prompts.READ_HEAD_FILES in tail


def test_a_resumed_pushback_keeps_its_history_note(env, no_spawn, monkeypatch):
    """codex-2 of t-9c5e65: only a follow-up's history note is cut to the pointer."""
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    claude.send("codex-1: that path never runs.", thread=tid)
    claude.request_review("codex", str(repo), base, h1, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "push back" in p and "This pass, in short" not in p
    assert prompts.HISTORY_BRIEF_LOOKUP.format(base=base, how=prompts.HISTORY_LOOKUP_KNOWN.format(tools="git")) in p
    assert "Reading and sandbox rules" not in p and "\nCommands: your working directory has moved" in p


def test_antigravity_keeps_its_run_in_copy_line_and_its_file_list(env, no_spawn, monkeypatch):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    _, c, _, _ = two_passes(env, monkeypatch, agent="antigravity")
    p = c["argv"][-1]
    top, tail = split(p[p.index("The change you reviewed earlier"):])
    assert "- How: agent-bus's run_in_copy tool" in top and "- PATH:" in top
    assert "Files in the copy: the ones listed in your earlier pass" in tail


def test_the_third_pass_keeps_the_short_verdict_rules_at_the_end(env, no_spawn, monkeypatch):
    _, second, third = _three_passes(env, monkeypatch)
    for p in (second, third):
        assert p.count("This pass, in short") == 1
        # The settling rules in the checklist after the diff (#348): in short once it settled before.
        assert p.count("Which field goes where:") == 1 and p.index("Which field goes where:") > p.index("```diff")
    assert "as your last verdict did" in third and "as your last verdict did" not in second
    # Since #432 the third's session had the examples: the cases only.
    assert "For example" in second and "For example" not in third and "Say codex-1" not in third


def test_the_head_supplied_templates_keep_their_fields():
    # HISTORY_BRIEF and REVIEW_FOLLOWUP are in NAMES: an older head's text still loads (same fields).
    assert {"HISTORY_BRIEF", "REVIEW_FOLLOWUP"} <= set(headprompts.NAMES)
    assert set(headprompts.fields(prompts.HISTORY_BRIEF)) == {"tools", "base", "head"}
    for name in ("FOLLOWUP_TOP", "FOLLOWUP_COPY_COMMANDS", "FOLLOWUP_EXAMPLE", "HISTORY_POINTER"):
        assert name not in headprompts.NAMES  # installed only
