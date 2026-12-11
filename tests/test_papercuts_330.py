"""#330: a resumed follow-up's lead quotes each open finding's latest text, not its first
sentence (codex in t-3bf207 and t-46a106 looked the wording up in earlier replies), with its
location and the author's reply under it, within a cap per finding and in all."""
import json
import re

from agent_bus import prompts, worker
from agent_bus.service import Service
from agent_bus.worker import LEAD_TEXT_MAX, confirm_lead, lead_text

from test_review_rounds import calls, git_repo, run_job

LONG = ("First sentence names the bug. Second says why it matters on the secondary rate limit path. "
        "Third gives the fix: parse both forms and clamp the wait to the deadline.")


def test_lead_text_is_one_line_and_cut_at_a_word_with_a_mark():
    assert lead_text("One.\n  Two.") == "One. Two."
    assert lead_text(None) == ""
    cut = lead_text("word " * 400)
    assert cut.endswith(prompts.LEAD_CUT) and len(cut) <= LEAD_TEXT_MAX + len(prompts.LEAD_CUT)
    assert cut[:-len(prompts.LEAD_CUT)].split(" ") == ["word"] * (len(cut[:-len(prompts.LEAD_CUT)].split(" ")))
    assert lead_text("x" * 5000, cap=None) == "x" * 5000


def test_each_open_finding_is_quoted_whole_within_its_cap():
    prior = {"codex-1": {"severity": "high", "file": "a.py", "line": 1, "comment": LONG},
             "codex-2": {"severity": "medium", "file": "b.py", "line": 2, "comment": "y " * 2000},
             "codex-3": {"severity": "medium", "file": "c.py", "line": 3, "comment": "z " * 2000}}
    lead = confirm_lead("codex", "h" * 40, prior, kept={"codex-3"})
    assert f"- codex-1 [high] a.py:1: {LONG}\n" in lead
    # A long one is cut, visibly; one the last verdict kept with new text isn't (codex-3 of #212).
    assert lead.count(prompts.LEAD_CUT) == 1 and len(re.search(r"(y )+y?", lead)[0]) <= LEAD_TEXT_MAX
    assert ("z " * 1999 + "z") in lead


def test_many_findings_stay_within_the_total_cap():
    prior = {f"codex-{i}": {"severity": "high", "file": "a.py", "line": i, "comment": "x" * 3000}
             for i in range(1, 21)}
    lead = confirm_lead("codex", "h" * 40, prior)
    assert sum(map(len, re.findall("x{50,}", lead))) <= worker.EARLIER_TEXT_CAP
    assert all(f"- codex-{i} [high]" in lead for i in range(1, 21))


def test_a_resumed_follow_up_has_the_whole_finding_and_the_reply_under_it(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "a.txt", "line": 1, "severity": "high", "comment": LONG}]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    h2 = commit("two\n")
    claude.send("codex-1: both forms parsed now.", thread=tid)
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    p = calls(env)[-1]["prompt"]
    assert "resume" in calls(env)[-1]["argv"]
    entry = p[p.index("- codex-1 [high]"):p.index("```diff")]
    assert LONG in entry and "codex-1: both forms parsed now." in entry
    assert "full text in your last verdict" not in p


def test_an_updated_finding_gets_its_space_before_ordinary_ones():
    # codex-1 of #330: six long ordinary findings first must not eat into an updated one's
    # space; it is last, and stays last.
    prior = {f"codex-{i}": {"severity": "high", "file": "a.py", "line": i, "comment": "x" * 3000}
             for i in range(1, 7)}
    updated = "y" * 3990
    prior["codex-7"] = {"severity": "medium", "file": "b.py", "line": 7, "comment": updated}
    lead = confirm_lead("codex", "h" * 40, prior, kept={"codex-7"})
    assert f"- codex-7 [medium] b.py:7: {updated}\n" in lead
    assert sum(map(len, re.findall("[xy]{50,}", lead))) <= worker.EARLIER_TEXT_CAP
    assert [int(n) for n in re.findall(r"- codex-(\d) \[", lead)] == list(range(1, 8))
    # Without the priority the same rows would have cut it (the regression codex reproduced).
    plain = worker.capped_texts({fid: worker.lead_text(f["comment"], None) for fid, f in prior.items()})
    assert len(plain["codex-7"]) < len(updated)


def test_ordinary_findings_reserve_nothing_from_updated_ones():
    # codex-1 again: two updates that fit the cap together stay whole beside twenty ordinary
    # findings, which share what is left; every row still shows, in order.
    prior = {f"codex-{i}": {"severity": "high", "file": "a.py", "line": i, "comment": "x" * 3000}
             for i in range(1, 21)}
    for i in (21, 22):
        prior[f"codex-{i}"] = {"severity": "medium", "file": "b.py", "line": i, "comment": "y" * 3990}
    lead = confirm_lead("codex", "h" * 40, prior, kept={"codex-21", "codex-22"})
    assert lead.count("y" * 3990) == 2
    assert sum(map(len, re.findall("[xy]{50,}", lead))) <= worker.EARLIER_TEXT_CAP
    assert [int(n) for n in re.findall(r"- codex-(\d+) \[", lead)] == list(range(1, 23))
