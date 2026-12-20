"""#371: a resumed follow-up's verdict rules sat in two places, the lead's example (#325/#341/#361)
above the interdiff and the closing checklist (#348) after it (codex in t-994787 and t-4483e1).  The
lead now holds only the open findings and the notes on them; the schema, the example and the rules
(settle each id, which new findings may block, "file" with "line" for a move) sit together once, at
the end."""
import json

import pytest

from agent_bus import headprompts, peers, prompts, worker

from test_agy_commands_17 import offline
from test_followup_checklist_348 import OK, passes
from test_peer_commands import opt_in


def high(n: int) -> str:
    return json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": f"Broken {i}."} for i in range(n)]})


@pytest.mark.parametrize("n", [1, 2])
@pytest.mark.parametrize("agent", ["codex", "claude", "antigravity"])
def test_the_example_sits_with_the_rules_at_the_end(env, no_spawn, monkeypatch, agent, n):
    opt_in(env)
    if agent == "antigravity":
        offline(env)
        monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    _, second = passes(env, monkeypatch, agent, reply=high(n))
    ids = [f"{agent}-{i + 1}" for i in range(n)]
    head, tail = second[:second.index("```diff")], second[second.index("```diff"):]
    # The lead: the open findings, the pointer to the end, and no example or status rules.
    assert "Your open blocking findings" in head and "the format is at the end" in head
    for gone in ('{"verdict"', '"still_blocking"', "For example", "e.g."):
        assert gone not in head, gone
    assert "its rules\n  and an example are in the checklist at the end" in head
    # The end: settle, new findings, severity, then the Verdict line with the example, once.
    order = ["Before your verdict:", f"- Settle each open finding ({', '.join(ids)})", "- New findings", "- Severity:",
             "- Verdict:", "For example,", '{"verdict"', "Which field goes where:", "(Verdict format v"]
    assert [tail.index(s) for s in order] == sorted(tail.index(s) for s in order)
    assert second.count("For example,") == 1 and '"file" with "line"' in tail
    example = json.loads(tail[tail.index('{"verdict"'):].split("\n")[0])
    assert [e["id"] for e in example["earlier"]] == ids
    assert "\n\n\n" not in second


def test_after_an_approval_the_checklist_has_no_example(env, no_spawn, monkeypatch):
    _, second = passes(env, monkeypatch, reply=OK)
    assert "For example," not in second and '"earlier": [' not in second
    assert second.rstrip().endswith(")") and prompts.FOLLOWUP_FIELDS_NONE_OPEN + "." in second


def test_a_head_that_edits_the_rules_has_the_full_tail_and_its_example_there(env, no_spawn, monkeypatch):
    """The full tail (worker.checklist_ok false): the verdict format at the end with a complete
    example, also after a verdict that settled earlier findings (its short form had none, codex-1
    of t-2fc8a0), and the top block points at it, not at a checklist."""
    from test_papercuts_304 import _three_passes
    with headprompts.using(headprompts.Active(texts={"SEVERITY": prompts.SEVERITY + " Changed."})):
        assert not worker.checklist_ok()
    monkeypatch.setattr(worker, "checklist_ok", lambda: False)
    _, second, third = _three_passes(env, monkeypatch)
    assert "For example, closing codex-1" in second and "an \"earlier\" list, as your last\nverdict did" in third
    # Since #432 the third, whose session had the example, has the rules by case only.
    head, tail = third[:third.index("```diff")], third[third.index("```diff"):]
    assert "its\n  rules are in the verdict format at the end." in head and "For example" not in third
    assert not [ln for ln in tail.splitlines() if ln.lstrip().startswith('{"verdict"')]
    assert tail.index("Which field goes where:") < tail.index("(Verdict format v")
    for p in (second,):
        head, tail = p[:p.index("```diff")], p[p.index("```diff"):]
        assert '{"verdict"' not in head and "Before your verdict:" not in tail
        assert "its\n  rules and an example are in the verdict format at the end." in head
        assert "in the checklist at the end" not in p
        example = [ln for ln in tail.splitlines() if ln.lstrip().startswith('{"verdict"')]
        assert len(example) == 1 and [e["id"] for e in json.loads(example[0])["earlier"]] == ["codex-1"]
        assert tail.index(example[0]) < tail.index("(Verdict format v")


def test_the_example_is_installed_only_and_confirm_lead_still_loads():
    for name in ("FOLLOWUP_EXAMPLE", "FOLLOWUP_CASE_SOME", "FOLLOWUP_CASE_ONE", "FOLLOWUP_CHECKLIST"):
        assert name not in headprompts.NAMES
    assert set(headprompts.fields(prompts.FOLLOWUP_CHECKLIST)) == {"settle", "new", "still", "fields", "example"}
    # CONFIRM_LEAD, which a head may supply, keeps its fields; an older head's still names "the end".
    assert set(headprompts.fields(prompts.CONFIRM_LEAD)) == {"prev", "findings"}
    assert not hasattr(prompts, "LEAD_VERDICT")
