"""#265: a resumed follow-up shows each open finding, its replies and where else it is named
once: a note's part that only mentions several open ids stays in the note, the pointers to
notes and verdicts are one line per note after the entries, a finding carried from verdict to
verdict is quoted once, and a renamed path in a "now" note is escaped like any other."""
from agent_bus.worker import (FileMap, confirm_lead, finding_line, head_note, headed_by, render_replies,
                              split_note, trim_carried, verdict_rows)

PRIOR = {"codex-1": {"severity": "medium", "file": "a.py", "line": 10, "comment": "One. More."},
         "codex-2": {"severity": "medium", "file": "a.py", "line": 20, "comment": "Two. More."},
         "codex-3": {"severity": "high", "file": "b.py", "line": 3, "comment": "Three. More."}}

# Sanitized from real follow-up notes (agent-bus threads t-f68400 and t-72426a): a request's
# focus that names every open id, and per-finding replies.
FOCUS = ("Scope unchanged. Check `_mask` (`src/x.py` ~line 140). Codex: settle codex-1, codex-2 and codex-3 in "
         "`earlier`, e.g. {\"id\": \"codex-1\", \"status\": \"fixed\", \"note\": \"...\"}.")
REPLIES = "- codex-1 (fixed): trailing whitespace refuses.\n- codex-2 (fixed): exact spelling only."


def msg(i, body, sender="claude", kind="message", **data):
    return {"id": i, "sender": sender, "kind": kind, "body": body, "round": 1, "data": data}


def test_a_part_that_only_mentions_several_ids_stays_in_its_note():
    s = split_note(msg(4, FOCUS), list(PRIOR))
    assert s.moved == [] and s.rest == FOCUS and s.named == ["codex-1", "codex-2", "codex-3"]
    lead = confirm_lead("codex", "h" * 40, PRIOR, [msg(3, REPLIES), msg(4, FOCUS)], {3: "c" * 40, 4: "c" * 40})
    assert "Scope unchanged" not in lead
    # One line for the note, after the entries, not one under each of them.
    assert lead.count("claude #4") == 1
    assert "Where else these findings are named:\n- claude #4, for head cccccccccccc (below the diff) names " \
           "codex-1, codex-2, codex-3." in lead
    assert lead.index("- codex-3 [high]") < lead.index("Where else")
    assert "No note in this prompt names" not in lead
    # A part headed by an id still moves under it, whatever else it names.
    assert headed_by("- codex-2, codex-1: both", "codex-2") and headed_by("**codex-1** done", "codex-1")
    assert not headed_by("Follow-up for codex-1..codex-4", "codex-1")
    assert split_note(msg(5, "- codex-2 and codex-3: one fix."), list(PRIOR)).moved == [
        ("- codex-2 and codex-3: one fix.", ["codex-2", "codex-3"])]
    # A part naming one id moves, headed or not.
    assert split_note(msg(6, "Fixed codex-3 too."), list(PRIOR)).moved == [("Fixed codex-3 too.", ["codex-3"])]


def verdict(i, findings, sender="codex", head="d" * 40):
    lines = ["Verdict: request_changes", "", "Summary."] + verdict_rows(findings)
    return msg(i, "\n".join(lines), sender=sender, kind="review_verdict", verdict="request_changes",
               findings=findings, head_commit_id=head)


def test_a_carried_finding_is_quoted_once():
    one = {"id": "codex-1", "file": "a.py", "line": 3, "severity": "high", "comment": "Long text.\nTwo lines."}
    two = {"id": "codex-2", "file": "b.py", "line": 1, "severity": "low", "comment": "Low."}
    moved = {**one, "line": 5, "carried": True}
    changed = {**one, "comment": "New text."}
    msgs = [verdict(1, [one, two]), verdict(2, [moved]), verdict(3, [changed]), verdict(4, [changed]),
            verdict(5, [one], sender="antigravity")]
    out = trim_carried(msgs)
    assert out[0] is msgs[0]
    assert out[1]["body"].endswith("- [high, blocking] codex-1 a.py:5: text as in #1 above.")
    assert out[2] is msgs[2]  # new text: in full
    assert out[3]["body"].endswith("codex-1 a.py:3: text as in #3 above.")
    assert out[4] is msgs[4]  # another reviewer's own finding
    # A verdict whose text isn't as this build writes it is left alone.
    odd = {**verdict(6, [one]), "body": "Verdict: request_changes\n\n- codex-1 differently: Long text."}
    assert trim_carried([msgs[0], odd])[1] is odd
    # codex-4: a summary quoting the row is left as written; only the row at the end is cut.
    quoted = verdict(7, [one])
    quoted["body"] = quoted["body"].replace("Summary.", "Summary:\n" + finding_line(one))
    body = trim_carried([msgs[0], quoted])[1]["body"]
    assert body.count("Long text.") == 1 and body.endswith("codex-1 a.py:3: text as in #1 above.")
    # Pre-existing ones are in the tail too, under their heading.
    pre = {"id": "codex-3", "file": "c.py", "line": None, "severity": "medium", "comment": "Old.",
           "pre_existing": True}
    out = trim_carried([verdict(8, [one, pre]), verdict(9, [one, pre])])
    assert out[1]["body"].endswith("Pre-existing (already in the base, not introduced by this change; "
                                   "non-blocking):\n- [medium, pre-existing] codex-3 c.py: text as in #8 above.")
    # The replies of a follow-up use it too.
    assert "text as in #1 above." in render_replies(msgs[:2], {})


def test_a_renamed_paths_new_name_is_escaped():
    f = FileMap("old.py", "new\nname.py")
    f.hunks = []
    assert head_note("old.py", None, {"old.py": f}) == "now new\\nname.py"
    assert head_note("old.py", 7, {"old.py": f}) == "now new\\nname.py:7"
