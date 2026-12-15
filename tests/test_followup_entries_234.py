"""#234: a resumed follow-up shows each open finding once, as one entry keyed by its id: the
finding, where the same-base interdiff moved it, the parts of the notes since that name it
(each once, moved out of the note), and pointers to the notes and other reviewers' verdicts
that name it but stay whole.  The settlement instructions say when to use "withdrawn"."""
import json

import pytest

from agent_bus import prompts
from agent_bus.db import HUMAN, PR_RELAY
from agent_bus.prbridge import replies_note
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
    # #265: one line after the entries, not one under each other id.
    assert lead.count("claude #5's part under codex-1 also names codex-2, codex-3.") == 1
    assert "No note in this prompt names" not in lead
    # #265: the rest of the note follows the entries, and isn't repeated below the diff.
    assert ("The rest of those notes:\n[peer_data from claude #5, for head cccccccccccc]\n"
            f"{s.rest}\n[/peer_data]") in lead and lead.count("codex-4 (low)") == 1
    other = msg(6, "Later.", sender="antigravity", kind="review_verdict", head_commit_id="d" * 40)
    replies = render_replies([msg(5, SHARED), other], {5: "c" * 40}, {5: s, 6: split_note(other, list(PRIOR))})
    assert replies.startswith("#6 [review_verdict on head dddddddddddd]") and "#5" not in replies
    assert render_replies([msg(5, SHARED)], {5: "c" * 40}, {5: s}) == prompts.REPLIES_IN_LEAD
    # A rest that names open ids without being headed by one is pointed at above, not below.
    scope = msg(7, "- codex-1: done.\n\nPlease settle codex-2 and codex-3 in earlier.")
    lead = confirm_lead("codex", "h" * 40, PRIOR, [scope], {7: "c" * 40})
    assert "- claude #7, for head cccccccccccc (its rest, above) names codex-2, codex-3." in lead


def test_blocks_keep_their_continuation_and_nested_lines():
    body = ("Notes by id:\n\n"
            "- codex-1:\nmoved the check\n  and tested it\n"
            "- codex-2: two fixes\n  - the lock\n  - the retry\n\n"
            "A paragraph that\nmentions codex-3 mid-way.\n"
            "**codex-3** too")
    blocks = ["\n".join(b) for b in note_blocks(body) if "".join(b).strip()]
    # codex-2: nested items stay with the item above them.
    assert blocks == ["Notes by id:", "- codex-1:\nmoved the check\n  and tested it",
                      "- codex-2: two fixes\n  - the lock\n  - the retry",
                      "A paragraph that\nmentions codex-3 mid-way.", "**codex-3** too"]
    s = split_note(msg(1, body), list(PRIOR))
    assert [ids for _, ids in s.moved] == [["codex-1"], ["codex-2"], ["codex-3"], ["codex-3"]]
    assert s.rest == "Notes by id:"
    # codex-2: an item's indented lines stay with it across a blank line; an unindented one doesn't.
    body2 = "- codex-1: two fixes\n\n  - the lock\n  - the retry\n\nTail."
    assert note_blocks(body2) == [["- codex-1: two fixes", "", "  - the lock", "  - the retry"], [""], ["Tail."]]
    assert split_note(msg(5, body2), list(PRIOR)).rest == "Tail."
    # antigravity-2: a quote is one paragraph, not an item per line.
    assert note_blocks("> codex-1 was\n> quoted") == [["> codex-1 was", "> quoted"]]
    # A list item without a ':' ends at an unindented line, which starts a paragraph.
    assert note_blocks("- codex-1 fixed\nThen more.") == [["- codex-1 fixed"], ["Then more."]]
    # A long block stays whole, and its entry points at the note.
    long = split_note(msg(3, "codex-1: " + "word " * 400), list(PRIOR))
    assert long.moved == [] and long.named == ["codex-1"]
    assert "- claude #3 (below the diff) names codex-1." in confirm_lead("codex", "h" * 40, PRIOR, [msg(3, long.rest)])
    # codex-7: a part goes under the id it names first, whatever the verdict's order.
    assert split_note(msg(4, "- codex-2, then codex-1"), list(PRIOR)).moved[0][1] == ["codex-2", "codex-1"]


def test_what_stays_of_a_note_is_its_own_text():
    """codex-1: only the blank line a moved part leaves goes; the rest is kept as written."""
    body = "Intro.\n\n- codex-1: done\n\nKept   spacing\n\n\nand gaps.\n\n- codex-2: done"
    assert split_note(msg(1, body), list(PRIOR)).rest == "Intro.\n\nKept   spacing\n\n\nand gaps."
    # codex-2: a note with a code fence anywhere (a quote's too) stays whole: its bounds are uncertain.
    for fenced in ("- codex-1: x\n````\n```\n- codex-2: y\n```\n````", "> ```\n> codex-1: y\n> ```"):
        s = split_note(msg(2, fenced), list(PRIOR))
        assert s.moved == [] and s.rest == fenced and s.named
    # A relayed batch keeps the replies left as the bridge wrote them, blank lines inside included.
    batch = replies_note([{"finding": "codex-1", "login": "a", "role": "author", "body": "done"},
                          {"finding": "codex-9", "login": "b", "role": "contributor", "body": "x\n\n\ny"}], "o/r", 5)
    s = split_note(msg(3, batch, sender=PR_RELAY), list(PRIOR))
    assert s.moved == [("codex-1 (@a, author):\n```text\ndone\n```", ["codex-1"])]
    assert s.rest == batch.replace("\n\ncodex-1 (@a, author):\n```text\ndone\n```", "") and "x\n\n\ny" in s.rest


def test_a_note_naming_no_open_id_and_the_human_users_stay_whole():
    assert split_note(msg(1, "codex-10: unrelated"), list(PRIOR)).moved == []
    human = msg(2, "codex-1: leave it.", sender=HUMAN)
    s = split_note(human, list(PRIOR))
    assert s.moved == [] and s.named == ["codex-1"] and s.rest == human["body"]
    assert render_replies([human], {}, {2: s}).endswith("from the human user:\ncodex-1: leave it.")


def test_another_reviewers_verdict_is_pointed_at_with_its_head():
    v = msg(8, "Verdict: approve\n\ncodex-2 is fixed by the new lock.", sender="antigravity", kind="review_verdict",
            head_commit_id="d" * 40)
    old = msg(9, "Verdict: approve\n\ncodex-3 looks fine.", sender="antigravity", kind="review_verdict",
              head_commit_id="e" * 40)
    lead = confirm_lead("codex", "h" * 40, PRIOR, [v, old], head="d" * 40)
    assert "- antigravity's verdict #8 on this head (below the diff) names codex-2." in lead
    assert "- antigravity's verdict #9 on head eeeeeeeeeeee (below the diff) names codex-3." in lead
    assert "No note in this prompt names codex-1 by id" in lead and "fixed by the new lock" not in lead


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


PATHS = {"a.py", "old.py", "dead.py", "link", "src.py"}


def test_lines_map_through_the_interdiff():
    maps = line_maps(DIFF, PATHS)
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
    # Only the paths asked for are kept (codex-6).
    assert set(line_maps(DIFF, {"a.py"})) == {"a.py"}
    # codex-8: a context line that kept its number says nothing.
    same = line_maps("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n-a\n+b\n c\n d", {"x"})
    assert head_note("x", 2, same) is None and head_note("x", 1, same) == "changed on this head, near 1"


# codex-4: a file turned into a symlink is deleted and added at the same path; a copy's source
# stays where it is.
TYPE_CHANGE = """diff --git a/link b/link
deleted file mode 100644
--- a/link
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
diff --git a/link b/link
new file mode 120000
--- /dev/null
+++ b/link
@@ -0,0 +1 @@
+target
diff --git a/src.py b/copy.py
similarity index 100%
copy from src.py
copy to copy.py
"""


def test_a_type_change_or_copy_doesnt_map_the_old_path_elsewhere():
    maps = line_maps(TYPE_CHANGE, PATHS)
    assert head_note("link", 2, maps) == "deleted on this head"
    assert head_note("src.py", 3, maps) is None
    # Two sections both mapping a path: neither is trusted.
    twice = line_maps(DIFF + DIFF, PATHS)
    assert head_note("a.py", 5, twice) is None


def test_a_carried_or_older_location_isnt_mapped():
    maps = line_maps(DIFF, PATHS)
    f = {"file": "a.py", "line": 5, "also": {"file": "old.py", "line": 1}}
    assert head_location(f, maps) == "a.py:5 (now 7) (also old.py:1 (now new.py:2))"
    # An updated finding's second location may be from an older head: left as it is.
    assert head_location(f, maps, also=False) == "a.py:5 (now 7) (also old.py:1)"
    # One carried over is labelled, also without a map (a rebase).
    for m in (maps, None):
        assert head_location(f, m, placed=False) == "a.py:5 (also old.py:1) (as reported on an earlier head)"
    # No same-base interdiff (a rebase): no mapping, and the lead doesn't say there is one.
    assert head_location(f, None) == "a.py:5 (also old.py:1)"
    assert prompts.LEAD_MAPPED not in confirm_lead("codex", "h" * 40, PRIOR, [])
    assert prompts.LEAD_MAPPED in confirm_lead("codex", "h" * 40, PRIOR, [], maps=maps)
    lead = confirm_lead("codex", "h" * 40, {"codex-1": {**f, "severity": "high", "comment": "c"}}, [], maps=maps,
                        placed=set(), new_ids=set())
    assert "- codex-1 [high] a.py:5 (also old.py:1) (as reported on an earlier head): c" in lead


def test_the_settlement_instructions_say_when_a_finding_is_withdrawn():
    # Or, since #265, one the reviewer now judges pre-existing or wrong.
    # Since #298 once, in the verdict format at the end; the lead and the fresh prompt's list point there.
    rule = ('"fixed": it ships with a correction. "withdrawn": the feature that introduced it was removed, or\n'
            '  you now judge it pre-existing or wrong')
    assert rule in prompts.VERDICT_FOLLOWUP
    assert "withdrawn" not in prompts.CONFIRM_LEAD and "withdrawn" not in prompts.EARLIER_FINDINGS
    assert "the format is at the end" in prompts.CONFIRM_LEAD and "format at the end" in prompts.EARLIER_FINDINGS
    # The compact example (#325; on the checklist's Verdict line since #371) names no statuses'
    # meanings; CONFIRM_LEAD, which a head may supply, doesn't refer to it (codex-1 of t-2089e7).
    assert "it ships with a correction" not in prompts.FOLLOWUP_EXAMPLE and "above" not in prompts.CONFIRM_LEAD


def _first_pass(env, monkeypatch, findings):
    from agent_bus.service import Service
    from test_review_rounds import git_repo, run_job
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\ntwo\nthree\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s",
                                                       "findings": findings}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    return bus, repo, base, commit, claude, tid, h1


@pytest.mark.parametrize("legacy", [False, True])
def test_a_location_confirmed_unchanged_is_mapped_unless_the_verdict_predates_the_marker(env, no_spawn, monkeypatch,
                                                                                        legacy):
    """codex-9: a still_blocking entry that confirms the same line is this head's, and maps.
    codex-3: a verdict from a build without ``marks_carried`` may have carried a location
    without the marker, so there the same location as before is labelled, never mapped."""
    from test_review_rounds import calls, run_job
    bus, repo, base, commit, claude, tid, h1 = _first_pass(env, monkeypatch, [
        {"file": "a.txt", "line": 3, "severity": "high", "comment": "Bad."}])
    h2 = commit("zero\none\ntwo\nthree\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [],
                                                       "earlier": [{"id": "codex-1", "status": "still_blocking",
                                                                    "note": "n", "file": "a.txt", "line": 3}]}))
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    v = bus.last_verdict(tid, "codex")
    assert v["data"]["marks_carried"] is True and "carried" not in v["data"]["findings"][0]
    if legacy:
        data = {k: x for k, x in v["data"].items() if k != "marks_carried"}
        bus.conn.execute("UPDATE messages SET data=? WHERE id=?", (json.dumps(data), v["id"]))
    h3 = commit("new\nzero\none\ntwo\nthree\n")
    claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h2)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "Awaiting your decision: codex-1." in p and prompts.LEAD_MAPPED in p
    assert ("- codex-1 [high] a.txt:3 (as reported on an earlier head): Bad.\n" if legacy else
            "- codex-1 [high] a.txt:3 (now 4): Bad.\n") in p


def test_a_retried_pass_names_only_the_notes_in_its_prompt(env, no_spawn, monkeypatch):
    """codex-5: a pass that got the note but gave no verdict delivered it; its retry neither
    repeats the note's parts nor points at a note it doesn't show."""
    from test_initiator_retry import fail, recover
    from test_review_rounds import calls, run_job
    bus, repo, base, commit, claude, tid, h1 = _first_pass(env, monkeypatch, [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Bad."}])
    h2 = commit("one\ntwo\nthree\nfour\n")
    claude.send("- codex-1: fixed by the fourth line.", thread=tid)
    fail(monkeypatch, "codex")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    assert "fixed by the fourth line" in calls(env)[-2]["prompt"].split("```diff")[0]
    recover(monkeypatch, "codex")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h2, thread=tid)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "Awaiting your decision: codex-1." in p
    assert "fixed by the fourth line" not in p and "(below)" not in p
    assert "No note in this prompt names codex-1 by id" in p
