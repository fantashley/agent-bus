"""#325: codex asked twice (t-e353de, t-156d70) for a compact verdict example, and the command
limits, near the work.  The full format stays once, at the end (#298); a one-line, valid-JSON
example sits in the first pass's short block and (since #371) in a resumed follow-up's closing
checklist, and
a follow-up's command limits go with its copy's path, ahead of the findings."""
import json

from agent_bus import prompts
from agent_bus.service import Service
from agent_bus.worker import verdict_skeleton

from test_papercuts_304 import _three_passes
from test_peer_commands import run_review
from test_review_rounds import calls, git_repo, run_job

HIGH = json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
    {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]})


def test_the_skeleton_is_valid_json_with_every_open_id():
    assert json.loads(verdict_skeleton([])) == {"verdict": "approve", "summary": "One paragraph.", "findings": []}
    v = json.loads(verdict_skeleton(["codex-1", "codex-2"]))
    assert [(e["id"], e["status"]) for e in v["earlier"]] == [("codex-1", "fixed"), ("codex-2", "fixed")]
    assert v["findings"] == [] and v["verdict"] == "approve"


def test_a_first_pass_has_the_example_and_the_limits_in_its_short_block(env, no_spawn, monkeypatch):
    from test_peer_commands import opt_in
    opt_in(env)
    tid, by = run_review(env, monkeypatch, reviewers=("codex", "antigravity"))
    for agent in ("codex", "antigravity"):
        p = by[agent]["prompt"]
        short = p[p.index("This pass, in short:"):p.index("Severity, and what blocks")]
        assert verdict_skeleton([]) in short and 'Its rules are the last\n  section, "=== VERDICT FORMAT ===".' in short
        assert '"earlier"' not in short
        # The full format (and its example) once, after the diff.
        assert p.count("for a whole file") == 1 and p.index("for a whole file") > p.index("```diff")
    # codex runs commands with a shell: the output rule once, in its own line (#343, #353).
    codex = by["codex"]["prompt"]
    assert codex.count(prompts.FIRST_OUTPUT.format(file="<path>")) == 1 and "Keep command output small" not in codex


def test_a_read_only_first_pass_has_no_command_limits(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", HIGH)
    tid = Service(bus, "claude", bus.register_session("claude")).request_review("codex", str(repo), base, h1)
    run_job(bus, tid["thread"]["id"])
    p = calls(env)[-1]["prompt"]
    assert "- Commands: only targeted checks" not in p and prompts.FIRST_OUTPUT.format(file="<path>") in p
    assert verdict_skeleton([]) in p


def test_a_resumed_follow_up_shows_the_example_with_the_checklist(env, no_spawn, monkeypatch):
    first, second, third = _three_passes(env, monkeypatch)
    for p in (second, third):
        lead = p[p.index("Your open blocking findings"):p.index("```diff")]
        assert '{"verdict"' not in lead  # #371: with the rules at the end, not in the lead
        # Since #432 only on the first pass that settles findings: the third's session had it.
        if p is second:
            assert p.index("Before your verdict:") < p.index(verdict_skeleton(["codex-1"]))
        else:
            assert verdict_skeleton(["codex-1"]) not in p
        # The limits with the copy's path, PATH and network, above the findings (#339).
        top = p[:p.index("Your open blocking findings")]
        assert "only targeted checks there, never the whole test suite" in top
        assert p.count("whole test suite") == 1 and p.index("- PATH:") < p.index("Your open blocking findings")
        # The settling rules still once, at the end (since #348 in the checklist).
        assert p.count("Which field goes where:") == 1 and p.index("Which field goes where:") > p.index("```diff")
