"""#234: a resumed follow-up shows each open finding once, as one entry keyed by its id: the
finding, where the same-base interdiff moved it, the parts of the notes since that name it
(each once, moved out of the note), and pointers to the notes and other reviewers' verdicts
that name it but stay whole.  The settlement instructions say when to use "withdrawn"."""
from agent_bus import prompts
from agent_bus.db import HUMAN
from agent_bus.worker import (confirm_lead, head_location, head_note, line_maps, note_blocks, render_replies,
                              split_note)

PRIOR = {"codex-1": {"severity": "medium", "file": "a.py", "line": 10, "comment": "One. More."},
         "codex-2": {"severity": "medium", "file": "a.py", "line": 20, "comment": "Two. More."},
         "codex-3": {"severity": "high", "file": "b.py", "line": 3, "comment": "Three. More."}}

# Sanitized from a real note (agent-bus thread t-b0947c): one line answers three findings.
SHARED = ("New head 50d6eabdb783 (same base 583a9eb8). It drops item 4 from this PR:\n"
          "- codex-1, codex-2, codex-3: all three are about item 4. Removed, not fixed.\n"
          "- codex-4 (low): it was in the removed code, so it no longer applies.\n"
          "Full suite: 1669 passed.")


def msg(i, body, sender="claude", kind="message", **data):
    return {"id": i, "sender": sender, "kind": kind, "body": body, "round": 1, "data": data}


def test_a_line_naming_several_ids_moves_once_under_the_first():
    s = split_note(msg(5, SHARED), list(PRIOR))
    assert s.moved == [("- codex-1, codex-2, codex-3: all three are about item 4. Removed, not fixed.",
                        ["codex-1", "codex-2", "codex-3"])]
    assert s.rest == ("New head 50d6eabdb783 (same base 583a9eb8). It drops item 4 from this PR:\n"
                      "- codex-4 (low): it was in the removed code, so it no longer applies.\n"
                      "Full suite: 1669 passed.")
    lead = confirm_lead("codex", "h" * 40, PRIOR, [msg(5, SHARED)], {5: "c" * 40})
    assert lead.count("all three are about item 4") == 1
    assert lead.index("- codex-1 [medium]") < lead.index("all three") < lead.index("- codex-2 [medium]")
    assert lead.count("  claude #5 also names it in its part under codex-1 above.") == 2
    assert "No note names" not in lead
    replies = render_replies([msg(5, SHARED)], {5: "c" * 40}, {5: s}, list(PRIOR))
    assert replies.startswith("#5 [message, before the pass on head cccccccccccc; its parts naming codex-1, "
                              "codex-2, codex-3 are under them at the top] round 1 from claude:\n[peer_data")
    assert "codex-4 (low)" in replies and "all three" not in replies


def test_blocks_keep_their_continuation_lines_and_fences():
    body = ("Notes by id:\n\n"
            "- codex-1:\nmoved the check\n  and tested it\n"
            "- codex-2: see below\n```\ncodex-2 in code\n```\n\n"
            "A paragraph that\nmentions codex-3 mid-way.\n"
            "**codex-3** too")
    blocks = [t for t, _ in note_blocks(body) if t]
    assert blocks == ["Notes by id:", "- codex-1:\nmoved the check\n  and tested it",
                      "- codex-2: see below\n```\ncodex-2 in code\n```",
                      "A paragraph that\nmentions codex-3 mid-way.", "**codex-3** too"]
    s = split_note(msg(1, body), list(PRIOR))
    # A block with a code fence stays where it is; its entry points at the note.
    assert [ids for _, ids in s.moved] == [["codex-1"], ["codex-3"], ["codex-3"]]
    assert s.named == ["codex-2"] and "codex-2 in code" in s.rest and "moved the check" not in s.rest
    lead = confirm_lead("codex", "h" * 40, PRIOR, [msg(1, body)])
    assert "  Also named in claude #1 (below)." in lead
    # A list item without a ':' ends at an unindented line, which starts a paragraph.
    assert [t for t, _ in note_blocks("- codex-1 fixed\nThen more.")] == ["- codex-1 fixed", "Then more."]
    # An id in a fence's own text names nothing; a long block stays whole too.
    assert split_note(msg(2, "```\ncodex-1\n```"), list(PRIOR)).named == []
    long = split_note(msg(3, "codex-1: " + "word " * 400), list(PRIOR))
    assert long.moved == [] and long.named == ["codex-1"]


def test_a_note_naming_no_open_id_and_the_human_users_stay_whole():
    assert split_note(msg(1, "codex-10: unrelated"), list(PRIOR)).moved == []
    human = msg(2, "codex-1: leave it.", sender=HUMAN)
    s = split_note(human, list(PRIOR))
    assert s.moved == [] and s.named == ["codex-1"] and s.rest == human["body"]
    assert render_replies([human], {}, {2: s}, list(PRIOR)).endswith("from the human user:\ncodex-1: leave it.")


def test_another_reviewers_verdict_is_pointed_at_with_its_head():
    v = msg(8, "Verdict: approve\n\ncodex-2 is fixed by the new lock.", sender="antigravity", kind="review_verdict",
            head_commit_id="d" * 40)
    old = msg(9, "Verdict: approve\n\ncodex-3 looks fine.", sender="antigravity", kind="review_verdict",
              head_commit_id="e" * 40)
    lead = confirm_lead("codex", "h" * 40, PRIOR, [v, old], head="d" * 40)
    assert "  Also named in antigravity's verdict #8 on this head (below)." in lead
    assert "  Also named in antigravity's verdict #9 on head eeeeeeeeeeee (below)." in lead
    assert "No note names codex-1." in lead and "fixed by the new lock" not in lead


DIFF = """diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -2,0 +3,2 @@ def f():
+new
+new
@@ -10,3 +12,2 @@ def g():
 ctx
-gone
 ctx
diff --git a/old.py b/new.py
similarity index 90%
rename from old.py
rename to new.py
--- a/old.py
+++ b/new.py
@@ -1,2 +1,3 @@
+top

 kept
diff --git a/dead.py b/dead.py
deleted file mode 100644
--- a/dead.py
+++ /dev/null
@@ -1 +0,0 @@
-x
"""


def test_lines_map_through_the_interdiff():
    maps = line_maps(DIFF)
    assert head_note("a.py", 1, maps) is None  # before every hunk
    assert head_note("a.py", 5, maps) == "now 7"  # after the insertion
    assert head_note("a.py", 10, maps) == "now 12"  # a context line inside a hunk
    assert head_note("a.py", 11, maps) == "changed on this head, near 13"  # its removed line
    assert head_note("a.py", 12, maps) == "now 13" and head_note("a.py", 40, maps) == "now 41"
    # A blank context line without its space, and a rename.
    assert head_note("old.py", 1, maps) == "now new.py:2" and head_note("old.py", 2, maps) == "now new.py:3"
    assert head_note("old.py", None, maps) == "now new.py" and head_note("a.py", None, maps) is None
    assert head_note("dead.py", 1, maps) == "deleted on this head"
    assert head_note("untouched.py", 3, maps) is None


def test_a_carried_or_older_location_isnt_mapped():
    maps = line_maps(DIFF)
    f = {"file": "a.py", "line": 5, "also": {"file": "old.py", "line": 1}}
    assert head_location(f, maps, also=True) == "a.py:5 (now 7) (also old.py:1 (now new.py:2))"
    # An updated finding's second location may be from an older head: left as it is.
    assert head_location(f, maps, also=False) == "a.py:5 (now 7) (also old.py:1)"
    assert head_location({**f, "carried": True}, maps, also=True) == \
        "a.py:5 (also old.py:1) (as reported on an earlier head)"
    # No same-base interdiff (a rebase): no mapping, and the lead doesn't say there is one.
    assert head_location(f, None, also=True) == "a.py:5 (also old.py:1)"
    assert prompts.LEAD_MAPPED not in confirm_lead("codex", "h" * 40, PRIOR, [])
    assert prompts.LEAD_MAPPED in confirm_lead("codex", "h" * 40, PRIOR, [], maps=maps)


def test_the_settlement_instructions_say_when_a_finding_is_withdrawn():
    rule = ('Use "withdrawn" when\nthe feature that introduced the finding was removed from the change, '
            'and "fixed" when it ships\nwith a correction.')
    assert rule in prompts.CONFIRM_LEAD
    assert ('"withdrawn" when the feature that introduced\nthe finding was removed from the change, "fixed" '
            'when it ships with a correction.') in prompts.EARLIER_FINDINGS
