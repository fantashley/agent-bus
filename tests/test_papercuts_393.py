"""#393: reviewer-prompt papercuts from the debriefs of eight Copilot review threads."""
import asyncio
import json
import re
from pathlib import Path

from agent_bus import mcp_server, prompts
from agent_bus.service import Service
from agent_bus.worker import confirm_lead, evidence_pointer, verdict_format

from test_review_rounds import calls, git_repo, run_job

ROOT = Path(__file__).resolve().parent.parent


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_a_still_blocking_entry_alone_requests_changes_with_findings_empty():
    # A reviewer reread the schema to see that an open blocker goes only in "earlier".
    prior = {"codex-1": {"id": "codex-1"}}
    from agent_bus.worker import followup_checklist
    for text in (verdict_format(prior), verdict_format(prior, brief=True, settled=True),
                 followup_checklist({"data": {"verdict": "request_changes"}}, prior, None, False),
                 followup_checklist({"data": {"earlier": [{"id": "codex-1"}]}}, prior, None, False)):
        assert re.search(r'"request_changes", even (when|with) "findings" (is )?empty', flat(text)), text
    assert prompts.VERDICT_FORMAT_VERSION >= 11


def test_no_note_names_an_id_says_a_note_may_answer_by_topic():
    prior = {"codex-1": {"severity": "high", "file": "a.py", "line": 1, "comment": "Bad."}}
    lead = confirm_lead("codex", "h" * 40, prior)
    assert "No note in this prompt names codex-1 by id (a note may still answer one by its topic)." in lead


def test_who_reads_a_findings_comment():
    # Every review: the thread, for the requester.  Review-only: posted as written to GitHub, so
    # a repository's rules for review comments apply (one reviewer added a required marker, one didn't).
    assert "posted, to the agent-bus thread for the requester" in flat(prompts.VERDICT_FORMAT)
    ro = flat(prompts.REVIEW_ONLY)
    assert ('each "comment" is posted as written: in an inline comment (one shared by the findings at the '
            "same line) or, for a line outside the diff, in the review's body.") in ro
    assert "include a marker they require in each finding, but no signature of your own" in ro
    assert prompts.REVIEW_ONLY in verdict_format({}, review_only=True)
    assert prompts.REVIEW_ONLY not in verdict_format({})


def test_copilot_gets_views_size_limit_and_the_long_line_hint():
    lines = flat(prompts.SEARCH_LINES)
    assert "view reads a file of up to about 20 KB at once: read a larger one in line ranges, or search it." in lines
    assert "A very long line in the diff" in lines
    # Its first line is still the one #390's test checks.
    assert prompts.SEARCH_LINES.startswith(" For line numbers to cite")


def test_the_progress_exception_names_where_it_is_asked_for():
    assert ('Post no progress updates, except the one-line "Progress:" notes a review asks for in its short '
            'block at the top (before your first tool call and at each check-in)') in prompts.COPILOT_HEADLESS


def test_session_start_steps_can_be_skipped_but_code_rules_apply():
    for text in (prompts.HEADLESS, prompts.COPILOT_HEADLESS, prompts.AGY_HEADLESS):
        assert ("agent-bus's instructions also take precedence over a repository's steps for starting a session "
                "(reading every AGENTS.md or a design page first, say): skip those unless they bear on this "
                "turn's task. The repository's rules about its code still apply.") in text


def test_requesters_are_told_to_paste_settings_and_runner_output(env):
    skill = flat((ROOT / "skills" / "agent-bus" / "SKILL.md").read_text())
    assert "Settings from elsewhere go in `evidence` too." in skill
    assert 'the runner\'s own result lines (`2410 passed, 2 skipped in 68s`), not only "tests pass"' in skill
    tools = asyncio.run(mcp_server.build("claude", bus=env["bus"]).list_tools())
    doc = flat(next(t.description for t in tools if t.name == "request_review"))
    assert "(the runner's own result lines, not only \"tests pass\")" in doc
    assert "settings the change depends on that are set where reviewers can't read them" in doc


def test_every_resumed_follow_up_keeps_the_verdict_reminder_at_the_top(env, no_spawn, monkeypatch):
    # A long interdiff compacted a reviewer's session, dropping the verdict format; the short
    # block's Verdict line kept it on track.  It is on every resumed pass, the third included.
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    heads = [commit("one\n")]
    blocking = {"file": "a.txt", "line": 1, "severity": "high", "comment": "Broken."}
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(
        {"verdict": "request_changes", "summary": "s", "findings": [blocking]}))
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, heads[0])["thread"]["id"]
    run_job(bus, tid)
    monkeypatch.setenv("FAKE_REPLY_CODEX", json.dumps(
        {"verdict": "request_changes", "summary": "s", "findings": [],
         "earlier": [{"id": "codex-1", "status": "still_blocking", "note": "Not yet."}]}))
    for text in ("two\n", "three\n"):
        heads.append(commit(text))
        claude.request_review("codex", str(repo), base, heads[-1], prev_head_commit_id=heads[-2])
        run_job(bus, tid)
        call = calls(env)[-1]
        assert "resume" in call["argv"]
        top = call["prompt"].split("```diff")[0]
        assert "This pass, in short" in top and '- Verdict: one JSON object at the end ("verdict"' in top


# ---------------------------------------------------------------- the newest comment's two items

def test_review_evidence_comes_after_the_diff_with_a_pointer_to_the_why(env, no_spawn):
    # codex on t-d36e18 read six rendered prompts before reaching the diff (settled in t-141648).
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    items = [{"title": "Rendered: first pass", "text": "RENDER-TEXT"},
             {"title": "change description", "text": "WHY-TEXT"}]
    tid = Service(bus, "claude", bus.register_session("claude")).request_review(
        "codex", str(repo), base, h1, evidence=items)["thread"]["id"]
    run_job(bus, tid)
    p = calls(env)[0]["prompt"]
    assert p.index("\n=== DIFF ===\n") < p.index("RENDER-TEXT") < p.index("WHY-TEXT") < p.index("\n=== VERDICT FORMAT ===\n")
    pointer = ('Evidence attached by claude: 2 items, after the diff, each at its "=== EVIDENCE <number> of 2 ===" '
               'marker. Item 2, "change description", says why the change is made: read it before the diff.')
    assert pointer in p and p.index(pointer) < p.index("\n=== DIFF ===\n")


def test_without_a_change_description_the_pointer_names_none(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    tid = Service(bus, "claude", bus.register_session("claude")).request_review(
        "codex", str(repo), base, commit("one\n"), evidence=[{"title": "log", "text": "x"}])["thread"]["id"]
    run_job(bus, tid)
    p = calls(env)[0]["prompt"]
    assert 'Evidence attached by claude: 1 item, after the diff, each at its "=== EVIDENCE <number> of 1 ===" marker.\n' in p
    assert "says why the change is made" not in p
    # A pull request's description, as `agent-bus pr` attaches it, is the why too; a title that
    # only contains the words isn't.
    pr = {"initiator": "claude", "refs": {"evidence": [
        {"title": "Change description of something else", "text": "x"},
        {"title": "PR #12 title and description (untrusted, from GitHub)", "text": "y"}]}}
    assert evidence_pointer(pr).endswith(
        ' Item 2, "PR #12 title and description (untrusted, from GitHub)", says why the change is made: read it '
        "before the diff.")


def test_a_discussion_suggests_function_sized_reads(env, no_spawn):
    # codex's first batched read of the named functions came back truncated (t-a753b2, t-d7af9b).
    bus, repo = env["bus"], env["repo"]
    git_repo(repo)
    tid = Service(bus, "claude", bus.register_session("claude")).start_discussion(
        "Which API?", peers=["codex", "antigravity"], repo=str(repo), max_rounds=1)["thread"]["id"]
    run_job(bus, tid)
    by = {c["agent"]: flat(c["prompt"]) for c in calls(env)}
    tip = ("Reading code: read the functions you need one at a time, each by its line range, rather than several "
           "functions or whole files in one read: a long read comes back cut short, and you then have to read it again.")
    for agent in ("codex", "antigravity"):
        assert by[agent].count(tip) == 1, agent
    assert "Find a definition with rg -n, then read its lines, numbered: nl -ba <file> | sed -n '120,220p'." in by["codex"]
    assert "rg -n" not in by["antigravity"]
    # A discussion with no repository to read has no such line.
    tid = Service(bus, "claude", bus.register_session("claude")).start_discussion(
        "Tabs or spaces?", peers=["codex"], max_rounds=1)["thread"]["id"]
    run_job(bus, tid)
    assert "Reading code:" not in calls(env)[-1]["prompt"]


def test_requesters_are_told_to_attach_excerpts():
    # The skill ships with the package (the README isn't in its build's source).
    skill = flat((ROOT / "skills" / "agent-bus" / "SKILL.md").read_text())
    assert "attach the changed excerpts of each rendered prompt (a few lines around each change)" in skill
    # A stable title, so a follow-up's render replaces it (codex-2 of t-c0b055): the head goes in the text.
    assert "under a title that stays the same, with the head it was rendered from in its text" in skill
    assert "paste each one's lines" in skill
    tools = {t.name: flat(t.description) for t in asyncio.run(mcp_server.build("claude").list_tools())}
    assert "attach the changed excerpts of each rendered prompt" in tools["request_review"]
    assert "after the diff" in tools["request_review"]
    assert "paste each one's lines (a function-sized excerpt" in tools["start_discussion"]


# ---------------------------------------------------------------- the debriefs of #397's review

def test_the_checklist_severity_line_names_a_still_blocking_entry():
    # codex in t-b2f21a: the severity line said only a high or medium finding requests changes,
    # while the settle line and the example request them with "findings" empty.
    from agent_bus.worker import followup_checklist
    mine = {"data": {"verdict": "request_changes"}}
    still = 'or an "earlier" entry is "still_blocking".'
    some = flat(followup_checklist(mine, {"codex-1": {"id": "codex-1"}}, None, False))
    assert f"\"request_changes\" if and only if a high or medium finding isn't pre_existing, {still}" in some
    approved = flat(followup_checklist({"data": {"verdict": "approve"}}, {}, "h" * 40, False))
    assert "if and only if a high or medium finding isn't pre_existing. - Verdict:" in approved
    assert '"earlier" entry is "still_blocking"' not in approved
    # The full tail's SEVERITY_BRIEF leaves it to VERDICT_FOLLOWUP, which follows it only with open findings.
    assert "still_blocking" not in prompts.SEVERITY_BRIEF


def test_prompts_say_the_output_cap_is_per_tool_call():
    # codex in t-5b231a and t-737051: its batch of function-sized reads was cut short as one.
    tip = flat(prompts.DISCUSSION_READS_SHELL)
    assert ("The output limit is on a whole tool call, all its commands together, so read one or two ranges per "
            "call, keeping its combined output small.") in tip
    assert "commands batched in one tool call share that limit" in flat(prompts.FIRST_OUTPUT)


def test_requesters_may_show_shared_rendered_wording_once():
    # codex in t-b2f21a: five evidence items each rendered the same new sentence.
    skill = flat((ROOT / "skills" / "agent-bus" / "SKILL.md").read_text())
    assert "Where several paths render the same new wording, one item can show it once and list those paths." in skill


# ---------------------------------------------------------------- which field goes where (t-682e0c, t-499750)

def test_every_path_with_open_findings_ends_with_which_field_goes_where():
    # codex took care over "findings" versus "earlier", above all for a finding that still blocks:
    # one checklist right after the example, on a fresh session, a resumed one and the checklist.
    from agent_bus.worker import earlier_where, followup_checklist
    prior = {"codex-1": {"id": "codex-1"}, "codex-2": {"id": "codex-2"}}
    where = earlier_where(list(prior))
    first_settle = followup_checklist({"data": {"verdict": "request_changes"}}, prior, None, False)
    settled = followup_checklist({"data": {"earlier": [{"id": "codex-1"}]}}, prior, None, False)
    # Since #432 a session that settled findings before gets the cases without the examples.
    cases = earlier_where(list(prior), worked=False)
    for text in (verdict_format(prior), verdict_format(prior, brief=True),
                 verdict_format(prior, brief=True, settled=True), first_settle, settled):
        flat_text = flat(text)
        if text in (first_settle, verdict_format(prior), verdict_format(prior, brief=True)):
            assert flat_text.count(flat(where)) == 1, text
            assert flat_text.index("For example") < flat_text.index("Which field goes where:")
        else:
            assert flat_text.count(flat(cases)) == 1, text
            assert "For example" not in text and "Say codex-1" not in text and '{"verdict"' not in text
        # The rules it states aren't repeated around it.
        for rule in ("Approve only when", "the verdict is then", '"depends_on" naming', "A new finding has no"):
            assert rule not in text, (rule, text)
        assert flat_text.count("Prior low findings need no entry") == 1
    # The checklist's new-findings line leaves where they go to it (codex-1 of t-7893e8).
    assert "- New findings: one blocks" in first_settle and prompts.FOLLOWUP_NEW_WHERE not in settled
    # Under the checklist's Verdict line, indented.
    assert "\n  Which field goes where:\n  - Fixed or withdrawn:" in first_settle
    # Nothing open: none of it.
    for text in (verdict_format({}, followup=True), followup_checklist({"data": {"verdict": "approve"}}, {}, "h" * 40,
                                                                       False)):
        assert "Which field goes where" not in text
    assert '- New findings (in "findings", with no "id"): one blocks' in text  # the checklist, nothing open
    assert ('Still blocking: "earlier" only, with "id", "note" and "status": "still_blocking". It may add '
            '"comment", "file" with "line"') in flat(where)
    assert '- A new problem: "findings" only, with no "id".' in flat(where)
