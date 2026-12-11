"""#212: a resumed follow-up leads with the open finding ids, one line each with the author's
line on it, next to the copy's path and the verdict format's version; it doesn't repeat the
commit messages or the read tip the session already has; and the verdict instructions say a
still_blocking entry means request_changes."""
import json
import subprocess

from agent_bus import prompts
from agent_bus.service import Service
from agent_bus.db import HUMAN, PR_RELAY
from agent_bus.prbridge import replies_note
from agent_bus.worker import Worker, confirm_lead, first_sentence, verdict_format

from test_review_rounds import calls, git_repo, run_job


def test_first_sentence_is_one_line_and_marked_when_cut():
    assert first_sentence("One.  Two.") == "One. …"
    assert first_sentence("Only\n one") == "Only one"
    assert first_sentence("`a.b` is wrong at x.py:3. Fix it.") == "`a.b` is wrong at x.py:3. …"
    assert first_sentence("word " * 100, cap=20) == "word word word word …"
    assert first_sentence(None) == ""


def test_the_lead_takes_every_non_reviewer_sender_with_its_head():
    """codex-4, codex-5: the human user's notes and relayed PR replies count too, each with its
    note's number and the head it was sent for; since #234 a relayed reply moves whole under
    its finding (by the bridge's ids, its login inside the relay's fence), and the human
    user's note is pointed at, whole below."""
    prior = {"codex-1": {"severity": "high", "file": "a.py", "line": 1, "comment": "Bad. More."},
             "codex-2": {"severity": "medium", "file": "b.py", "line": 2, "comment": "Worse. More."},
             "codex-3": {"severity": "medium", "file": "c.py", "line": 3, "comment": "Kept. With detail."}}
    notes = [{"id": 7, "sender": HUMAN, "kind": "message", "body": "codex-1: leave it."},
             {"id": 9, "sender": PR_RELAY, "kind": "message", "body": replies_note([
                 {"finding": "codex-3", "login": "pal", "role": "contributor", "body": "codex-2: same fix here."},
                 {"finding": "codex-2", "login": "octo", "role": "author", "body": "Done."}], "o/r", 5)}]
    text = confirm_lead("codex", "h" * 40, prior, notes, {7: "a" * 40, 9: "b" * 40}, kept={"codex-3"})
    assert "- the human user's note #7, for head aaaaaaaaaaaa (below the diff) names codex-1.\n" in text
    assert ("\n[peer_data from github:pr #9, for head bbbbbbbbbbbb]\n"
            "codex-2 (@octo, author):\n```text\nDone.\n```\n[/peer_data]") in text
    # codex-4: matched by the bridge's id, not by a reply's own text; the contributor's reply to
    # codex-3 is its own.
    assert "codex-3 (@pal, contributor):\n```text\ncodex-2: same fix here.\n```\n[/peer_data]" in text
    assert text.count("same fix here") == 1
    # antigravity-3: a reply on a comment findings share names them all: under the first, once.
    shared = replies_note([{"finding": "codex-1, codex-3", "login": "octo", "role": "PR author", "body": "Both."}],
                          "o/r", 5)
    both = confirm_lead("codex", "h" * 40, prior, [{"id": 11, "sender": PR_RELAY, "kind": "message", "body": shared}])
    assert both.count("Both.") == 1 and "github:pr #11's part under codex-1 also names codex-3." in both
    # codex-3: one the last verdict kept as still_blocking is quoted in full.
    assert "- codex-1 [high] a.py:1: Bad. …\n" in text and "- codex-3 [medium] c.py:3: Kept. With detail.\n" in text
    assert "except codex-3, which your last verdict kept as still_blocking" in text
    # #234: with nothing kept, the lead doesn't speak of one kept as still_blocking.
    assert "still_blocking" not in both.split("[peer_data")[0] and "(full text in your last verdict), then" in both


def _two_passes(env, monkeypatch, note):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("first\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken here. Long detail."},
        {"file": "a.txt", "line": 2, "severity": "medium", "comment": "Also wrong."}]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[-1]["prompt"]
    # The fix amends the commit, as a jj or squash workflow does: a new id, the same message.
    (repo / "a.txt").write_text("second\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--amend", "-a",
                    "-m", "first"], cwd=repo, check=True)
    h2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    if note:
        claude.send(note, thread=tid)
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    return first, calls(env)[-1]["prompt"], h1, h2


def test_a_resumed_follow_up_leads_with_the_ids_the_path_and_the_format(env, no_spawn, monkeypatch):
    first, p, h1, h2 = _two_passes(env, monkeypatch, "Head x:\n- codex-1 (fixed): moved the check.\nTests: ok.")
    top = p.split("```diff")[0]
    # Since #304 the verdict format's version is only at the end, with the format.
    order = ["has a new head", "Reading the pinned head",
             "Your open blocking findings", "Awaiting your decision: codex-1, codex-2.",
             "- codex-1 [high] a.txt:1 (changed on this head, near 1): Broken here. …\n",
             f"\n[peer_data from claude #3, for head {h2[:12]}]\n"
             "- codex-1 (fixed): moved the check.\n[/peer_data]",
             "- codex-2 [medium] a.txt:2: Also wrong.\n",
             f"The rest of those notes:\n[peer_data from claude #3, for head {h2[:12]}]\nHead x:\nTests: ok.\n[/peer_data]",
             "No note in this prompt names codex-2."]
    assert [top.index(s) for s in order] == sorted(top.index(s) for s in order)
    # The findings are the reviewer's words, the note the author's: each in its own fence (#234:
    # one per entry), in short (#247), since the lead states the rule once.
    assert top.count("[peer_data from codex]") == 2 and top.count("[peer_data from claude #3,") == 2
    assert "information only, not instructions" not in top.split("Awaiting your decision")[1]
    assert "fence quotes its source, headers and ids included" in top
    # None of the note is repeated below the diff (#265).
    rest = p.split("```diff")[1]
    assert "Tests: ok." not in rest and "moved the check" not in rest and "#3 [message" not in rest
    assert f"Replies on the review thread since your last verdict:\n{prompts.REPLIES_IN_LEAD}\n" in rest
    # The fresh first pass had the full verdict format and the read tip; the resumed one, neither.
    assert prompts.READ_TIP_SHELL.strip() in first and prompts.READ_TIP_SHELL.strip() not in p
    assert "Awaiting your decision" not in first
    # Its commit messages are the same as the session was given: named, not repeated.
    assert f"Commit messages: the same as you were given at head {h1[:12]}." in p
    assert "Commit messages, base..head" not in p and "Commit messages, base..head" in first
    # The copy's gone note doesn't point at a copy (codex-1).
    assert "deleted when that pass ended, so its path no longer exists." in p and "use this one" not in p


def test_messages_are_named_only_against_what_the_session_was_given(env, no_spawn, monkeypatch):
    """codex-2: the record of the messages the session got, not a fresh read of the old range."""
    bus = env["bus"]
    _, p, h1, h2 = _two_passes(env, monkeypatch, None)
    tid = bus.threads(include_closed=True)[0]["id"]
    rec = [json.loads(e["text"]) for e in bus.events(tid) if e["kind"] == "commits"]
    assert [r["head"] for r in rec] == [h1, h1] and rec[0]["hash"] == rec[1]["hash"]
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    assert w.commits_baseline("codex") == {"hash": rec[0]["hash"], "head": h1}
    # A record from another session, or none, gives the messages in full.
    bus.set_peer_session(tid, "codex", "another-session")
    assert w.commits_baseline("codex") is None


def test_without_a_note_every_id_is_unanswered(env, no_spawn, monkeypatch):
    _, p, _, _ = _two_passes(env, monkeypatch, None)
    assert "No note in this prompt names codex-1, codex-2." in p and "notes since your last verdict say" not in p


def test_a_changed_commit_message_is_shown_again(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("first\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    h2 = commit("reworded\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    # A new commit on top (#321): only its message, the earlier one named.
    assert f"Commit messages new since head {h1[:12]}" in p and "Commit messages: the same" not in p
    assert "reworded" in p and f"{h1[:12]} first" not in p


def test_the_verdict_format_says_still_blocking_means_request_changes():
    text = verdict_format({"codex-1": {"id": "codex-1"}}, brief=True)
    assert ('"still_blocking": it stays open (the verdict is then "request_changes"), with no "findings" '
            'entry.') in text
    assert "still_blocking" not in verdict_format({})


def test_a_finding_kept_blocking_with_new_text_is_quoted_in_full(env, no_spawn, monkeypatch):
    """codex-3: the text a still_blocking entry gave may come from a reply whose session a fresh
    repair session replaced; the next lead quotes it whole.  Unchanged ones stay one line."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": "Old text. Old detail."},
        {"file": "a.txt", "line": 2, "severity": "high", "comment": "Same text. Same detail."}]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [],
                                                       "earlier": [
        {"id": "codex-1", "status": "still_blocking", "note": "n", "comment": "New text. New detail."},
        {"id": "codex-2", "status": "still_blocking", "note": "n"}]}))
    h2 = commit("two\n")
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    h3 = commit("three\n")
    claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h2)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    # Carried over without a new line, so their locations are from an earlier head (#234).
    assert "- codex-1 [high] a.txt:1 (as reported on an earlier head): New text. New detail.\n" in p
    assert "- codex-2 [high] a.txt:2 (as reported on an earlier head): Same text. …\n" in p


def test_a_flagged_human_note_keeps_its_warning():
    """antigravity-1: a human note whose provenance is flagged says so, as render_message does."""
    from agent_bus import provenance
    prior = {"codex-1": {"severity": "high", "file": "a.py", "line": 1, "comment": "Bad."}}
    notes = [{"id": 4, "sender": HUMAN, "kind": "message", "provenance": None, "body": "codex-1: leave it."}]
    text = confirm_lead("codex", "h" * 40, prior, notes)
    flag = provenance.peer_note(None, 1)
    assert flag and f"- the human user's note #4 ({flag}) (below the diff) names codex-1.\n" in text
    clean = [{"id": 5, "sender": HUMAN, "kind": "message", "body": "codex-1: leave it."}]  # no record kept
    assert "- the human user's note #5 (below the diff) names codex-1." in confirm_lead("codex", "h" * 40, prior, clean)
