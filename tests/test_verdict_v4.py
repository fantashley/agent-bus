"""#151 stage 2, verdict format v4: a still-blocking "earlier" entry carries its own updates
(comment, location, second location) instead of the finding being listed in "findings" too, and
a finding may name a second location ("also") for an issue that spans files.  The older form
(listed in both) and older verdicts stay readable, by the worker and by the PR drafter."""

from agent_bus import prbridge, prompts
from agent_bus.service import Service
from agent_bus.worker import normalize_verdict, settle_earlier, settlement_problem, verdict_problem
from test_pr_review_skill import BASE, DIFF, H1, H2, finding, history, new_state, posted_state
from test_pr_review_skill import verdict as hist_verdict
from test_review_rounds import calls, git_repo, run_job
from test_reviewer_friction import HIGH, verdict

PRIOR = {"codex-1": {"id": "codex-1", "file": "a.txt", "line": 1, "severity": "high", "comment": "typo",
                     "also": {"file": "b.txt", "line": 4}},
         "codex-2": {"id": "codex-2", "file": "c.txt", "line": 9, "severity": "medium", "comment": "old",
                     "carried": True}}


def settle(**v):
    out = settle_earlier(normalize_verdict({"verdict": "request_changes", "summary": "s", "findings": [], **v}),
                         PRIOR)
    assert verdict_problem(out) is None and settlement_problem(out, PRIOR) is None
    return {f["id"]: f for f in out["findings"]}


def test_a_finding_may_name_a_second_location():
    v = normalize_verdict({"verdict": "request_changes", "findings": [
        {**HIGH, "also": {"file": "b.txt", "line": 7}},
        {**HIGH, "also": {"file": "b.txt", "line": "x"}},   # a bad line: the whole file
        {**HIGH, "also": {"file": "a.txt", "line": 1}},     # its own location: dropped
        {**HIGH, "also": {"line": 3}}, {**HIGH, "also": "b.txt"}, HIGH]})
    assert [f.get("also") for f in v["findings"]] == [
        {"file": "b.txt", "line": 7}, {"file": "b.txt", "line": None}, None, None, None, None]


def test_a_still_blocking_entry_updates_its_carried_finding():
    def entry(fid="codex-1", **kw):
        return {"id": fid, "status": "still_blocking", "note": "n", **kw}

    # No update: carried as it was, second location and all.
    by = settle(earlier=[entry(), entry("codex-2")])
    assert by["codex-1"] == {**PRIOR["codex-1"], "carried": True} and by["codex-2"] == PRIOR["codex-2"]
    # Only a new comment: still carried (its location isn't confirmed on this head).
    assert settle(earlier=[entry(comment="worse now")])["codex-1"]["comment"] == "worse now"
    assert settle(earlier=[entry(comment="worse now")])["codex-1"]["carried"] is True
    # A line without its file is no location update (#367): carried at its old location. A
    # location given is this head's, so not carried.
    f = settle(earlier=[entry(line=5)])["codex-1"]
    assert (f["file"], f["line"], f["also"], f.get("carried")) == ("a.txt", 1, {"file": "b.txt", "line": 4}, True)
    f = settle(earlier=[entry(file="a.txt", line=5)])["codex-1"]
    assert (f["file"], f["line"], f["also"], "carried" in f) == ("a.txt", 5, {"file": "b.txt", "line": 4}, False)
    f = settle(earlier=[entry("codex-2", file="d.txt")])["codex-2"]
    assert (f["file"], f["line"], "carried" in f) == ("d.txt", None, False)
    f = settle(earlier=[entry("codex-2", file="d.txt", line=2, also={"file": "e.txt", "line": None})])["codex-2"]
    assert (f["file"], f["line"], f["also"]) == ("d.txt", 2, {"file": "e.txt", "line": None})
    # "also": null drops the second location; a bad line is no update at all.
    assert "also" not in settle(earlier=[entry(also=None)])["codex-1"]
    assert settle(earlier=[entry(line="7")])["codex-1"]["carried"] is True
    # The older form, listed again in "findings": that listing wins over the entry's update.
    by = settle(earlier=[entry(line=99, comment="ignored")], findings=[{**HIGH, "id": "codex-1", "comment": "mine"}])
    assert (by["codex-1"]["line"], by["codex-1"]["comment"], "carried" in by["codex-1"]) == (1, "mine", False)
    # An update on a fixed entry is ignored; so is one for an id that isn't an earlier finding.
    v = settle_earlier(normalize_verdict({"verdict": "approve", "findings": [], "earlier": [
        {"id": "codex-1", "status": "fixed", "line": 3}, {"id": "codex-2", "status": "withdrawn"},
        {"id": "codex-9", "status": "still_blocking", "line": 3}]}), PRIOR)
    assert v["findings"] == [] and settlement_problem(v, PRIOR) is None


def test_a_finding_moved_to_another_file_never_pairs_the_new_line_with_the_old_file():
    # #367 (codex-5 of t-d89da8): first raised at the design doc's line 141; on the follow-up the
    # reviewer kept it blocking at the probe's line 752.  The location shown is one the reviewer
    # gave whole: the probe's line with the probe's path, or, from a bare line, the old one.
    prior = {"codex-5": {"id": "codex-5", "file": "docs/design.md", "line": 141, "severity": "high",
                         "comment": "old"},
             "codex-6": {"id": "codex-6", "file": "docs/design.md", "line": 136, "severity": "medium",
                         "comment": "other"}}

    def carried(**kw):
        v = settle_earlier(normalize_verdict({"verdict": "request_changes", "findings": [], "earlier": [
            {"id": "codex-5", "status": "still_blocking", "note": "n", "comment": "new", **kw},
            {"id": "codex-6", "status": "still_blocking", "note": "n", "file": "docs/design.md", "line": 121}]}),
            prior)
        return {f["id"]: (f["file"], f["line"], bool(f.get("carried"))) for f in v["findings"]}

    assert carried(file="docs/probe.py", line=752) == {
        "codex-5": ("docs/probe.py", 752, False), "codex-6": ("docs/design.md", 121, False)}
    assert carried(line=752) == {"codex-5": ("docs/design.md", 141, True), "codex-6": ("docs/design.md", 121, False)}
    # The examples a reviewer copies name the file with the line.
    from agent_bus.worker import followup_example, verdict_format
    for text in (followup_example(["codex-5"]), followup_example(["codex-5", "codex-6"]), verdict_format(prior)):
        assert '"file": "src/app.py", "line": 48' in text
    assert "a \"line\" without its \"file\" is ignored" in prompts.EARLIER_WHERE


def test_the_follow_up_format_asks_for_updates_on_the_entry():
    assert prompts.VERDICT_FORMAT_VERSION >= 11  # v11: #393, still_blocking alone requests changes; who reads a comment
    assert '"also": {"file": "src/other.py", "line": 40}' in prompts.VERDICT_FORMAT
    # Since #393 in EARLIER_WHERE, after the example.
    assert '- Fixed or withdrawn: "earlier" only' in prompts.EARLIER_WHERE
    assert ('- Severity changed (downgraded to low, say): "findings" only, with its "id", its new "severity",'
            in prompts.EARLIER_WHERE)
    # Head-loadable text (self_hosted_prompts) names no v4 fields: a v3 worker may parse the verdict.
    text = prompts.EARLIER_FINDINGS.format(head="h", findings="-")
    assert "the verdict format at the end says how" in text and '"line"' not in text and '"findings"' not in text


def test_the_worker_records_updates_in_the_finding_and_shows_both_locations(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    monkeypatch.setenv("FAKE_REPLY_CODEX", verdict("request_changes", [{**HIGH, "also": {"file": "b.txt", "line": 4}}]))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    v1 = bus.last_verdict(tid, "codex")
    assert v1["data"]["findings"][0]["also"] == {"file": "b.txt", "line": 4}
    assert "codex-1 a.txt:1 (also b.txt:4): typo" in v1["body"]

    # The first reply approves while still blocking (inconsistent); the repair gives no "earlier",
    # so the first reply's entry, update included, still settles codex-1.
    h2 = commit("two\n")
    monkeypatch.setenv("FAKE_REPLY_CODEX", verdict("approve", earlier=[
        {"id": "codex-1", "status": "still_blocking", "note": "moved", "file": "a.txt", "line": 2, "comment": "still a typo",
         "also": None}]))
    monkeypatch.setenv("FAKE_REPAIR_CODEX", verdict("request_changes", prose=""))
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    assert "- codex-1 [high] a.txt:1 (changed on this head, near 1) (also b.txt:4): typo" in calls(env)[-2]["prompt"]
    v2 = bus.last_verdict(tid, "codex")
    assert v2["data"]["verdict"] == "request_changes"
    assert v2["data"]["earlier"] == [{"id": "codex-1", "status": "still_blocking", "note": "moved"}]
    assert v2["data"]["findings"] == [{"file": "a.txt", "line": 2, "severity": "high", "comment": "still a typo",
                                       "id": "codex-1"}]
    assert "codex-1 still blocking: moved" in v2["body"] and "codex-1 a.txt:2: still a typo" in v2["body"]


def test_drafts_show_the_second_location():
    h = history(H1, hist_verdict("codex", H1, findings=[
        finding("codex-1", also={"file": "docs/new.md", "line": 2}),
        finding("codex-2", file="README.md", line=3, also={"file": "src/app.py", "line": None})]))
    d = prbridge.build_draft(new_state(), h, DIFF)
    (c,) = d["review"]["comments"]
    assert (c["path"], c["line"]) == ("src/app.py", 11)  # anchored at its first location
    assert c["body"].startswith("**[codex-1]** (high, blocking) broken\n\nAlso at `docs/new.md:2`.\n\n<!-- ")
    assert "**[codex-2]** (high, blocking) `README.md:3` (also `src/app.py`): broken" in d["review"]["body"]
    # Two findings sharing a line: each keeps its own second location.
    h = history(H1, hist_verdict("codex", H1, findings=[finding("codex-1", also={"file": "x.py", "line": 1})]),
                hist_verdict("antigravity", H1, findings=[finding("antigravity-1")]))
    (c,) = prbridge.build_draft(new_state(), h, DIFF)["review"]["comments"]
    assert "**codex-1** (codex; high, blocking) broken\n\nAlso at `x.py:1`.\n\n**antigravity-1**" in c["body"]
    assert "**antigravity-1** (antigravity; high, blocking) broken\n" in c["body"]


def test_drafts_anchor_a_finding_whose_entry_gave_this_heads_location():
    """A v4 still-blocking entry with a location is recorded uncarried, so it may be an inline
    comment; an older verdict's carried finding stays in the body (unchanged)."""
    first = hist_verdict("codex", H1, findings=[finding("codex-1", line=1)])
    entry = [{"id": "codex-1", "status": "still_blocking", "note": "n"}]
    moved = hist_verdict("codex", H2, findings=[finding("codex-1", line=12)], earlier=entry)
    d = prbridge.build_draft(new_state(H2), history(H2, first, moved), DIFF)
    assert [(c["path"], c["line"]) for c in d["review"]["comments"]] == [("src/app.py", 12)]
    carried = hist_verdict("codex", H2, findings=[finding("codex-1", line=12, carried=True)], earlier=entry)
    d = prbridge.build_draft(new_state(H2), history(H2, first, carried), DIFF)
    assert d["review"]["comments"] == [] and "`src/app.py:12`" in d["review"]["body"]
    assert BASE in d["key"]


def test_a_posted_finding_that_moved_says_where_it_is_now():
    """A still-open finding already on GitHub: its reply (or its body entry) gives this head's
    location, second one included, and its current text."""
    first = hist_verdict("codex", H1, findings=[finding("codex-1"), finding("codex-4", file="README.md", line=1)])
    entry = [{"id": i, "status": "still_blocking", "note": "n"} for i in ("codex-1", "codex-4")]
    moved = hist_verdict("codex", H2, earlier=entry, findings=[
        finding("codex-1", line=12, comment="moved", also={"file": "docs/new.md", "line": 1}),
        finding("codex-4", file="README.md", line=2, comment="still wrong")])
    state = posted_state()
    state["findings"] = {k: v for k, v in state["findings"].items() if k in ("codex-1", "codex-4")}
    d = prbridge.build_draft(state, history(H2, first, moved), DIFF)
    (r,) = d["replies"]
    assert r["body"].startswith(f"**[codex-1]** still open at `{H2[:12]}` (codex), `src/app.py:12` "
                                "(also `docs/new.md:1`): moved")
    assert "- still open: **codex-4** (codex) `README.md:2`: still wrong" in d["review"]["body"]


def test_a_still_open_entry_ending_in_its_own_marker_isnt_a_new_finding():
    """#219 (codex-5): the status goes before the id, so a comment that ends with the finding's
    own marker doesn't make its still-open body entry look like a new finding."""
    first = hist_verdict("codex", H1, findings=[finding("codex-4", file="README.md", line=1)])
    moved = hist_verdict("codex", H2, earlier=[{"id": "codex-4", "status": "still_blocking", "note": "n"}],
                         findings=[finding("codex-4", file="README.md", line=2,
                                           comment="see <!-- agent-bus-finding: codex-4 -->")])
    state = posted_state()
    state["findings"] = {"codex-4": state["findings"]["codex-4"]}
    d = prbridge.build_draft(state, history(H2, first, moved), DIFF)
    assert "- still open: **codex-4** (codex) `README.md:2`: see <!-- agent-bus-finding: codex-4 -->" \
        in d["review"]["body"]
    assert prbridge.body_findings(d) == set()


def test_a_settled_entry_ending_in_its_own_marker_isnt_a_new_finding():
    """#236: a body-only finding's settled entry puts its status before the id and its note on
    one line, so a note that ends with (or has a line of) the finding's own marker doesn't make
    the entry look like a new finding."""
    first = hist_verdict("codex", H1, findings=[finding("codex-4", file="README.md", line=1)])
    for note, shown in [("see <!-- agent-bus-finding: codex-4 -->", "see <!-- agent-bus-finding: codex-4 -->"),
                        ("gone\n- **[codex-4]** x <!-- agent-bus-finding: codex-4 -->",
                         "gone - **[codex-4]** x <!-- agent-bus-finding: codex-4 -->")]:
        fixed = hist_verdict("codex", H2, earlier=[{"id": "codex-4", "status": "fixed", "note": note}])
        state = posted_state()
        state["findings"] = {"codex-4": state["findings"]["codex-4"]}
        d = prbridge.build_draft(state, history(H2, first, fixed), DIFF)
        assert f"**Settled since the last review:**\n- fixed: **codex-4** (codex): {shown}\n" in d["review"]["body"]
        assert prbridge.body_findings(d) == set() and d["settled_in_body"] == {"codex-4": "fixed"}


def test_a_malformed_also_on_an_entry_keeps_the_second_location():
    """#219 (antigravity-1): an entry's "also" counts only as null or a location with a file;
    anything else is ignored, so the finding keeps its earlier second location."""
    keep = PRIOR["codex-1"]["also"]
    for bad in ("b.txt", {"line": 3}, {"file": ""}, {"file": "  "}, {"file": 7}, [], 0):
        entry = {"id": "codex-1", "status": "still_blocking", "note": "n", "also": bad}
        assert settle(earlier=[entry])["codex-1"]["also"] == keep, bad
    entry = {"id": "codex-1", "status": "still_blocking", "note": "n", "also": {"file": "z.txt", "line": 2}}
    assert settle(earlier=[entry])["codex-1"]["also"] == {"file": "z.txt", "line": 2}


def test_a_line_break_in_a_path_is_shown_escaped():
    """#219 (codex-4): a raw line break in a path, primary or second, would split a one-line
    body entry, so `body_findings` would miss it: it is shown escaped."""
    h = history(H1, hist_verdict("codex", H1, findings=[
        finding("codex-1", file="odd\nname.md", line=3, also={"file": "two\r\nlines.py", "line": None}),
        finding("codex-2", file="sep\u2028x.md", line=None)]))
    d = prbridge.build_draft(new_state(), h, DIFF)
    body = d["review"]["body"]
    assert "`odd\\nname.md:3` (also `two\\r\\nlines.py`)" in body and "`sep\\u2028x.md`" in body
    assert prbridge.body_findings(d) == {"codex-1", "codex-2"}
