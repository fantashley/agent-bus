"""A batch of the rolling papercuts issue #265."""
import json
import os
import re

import pytest

from agent_bus import prompts, snapshot, worker
from agent_bus import config as cfg
from agent_bus.db import HUMAN
from agent_bus.peers import PeerSetupError, adapter
from agent_bus.service import Service
from agent_bus.worker import Worker, confirm_lead, normalize_verdict, verdict_format, verdict_skeleton

from test_doctor import passive, run, set_config  # noqa: F401 (fixtures)
from test_peer_commands import opt_in
from test_read_repos import calls
from test_review_rounds import git_repo


def test_a_findings_path_stays_exact_and_its_row_one_line():
    """From #250: a path with line breaks made a follow-up lead's row span lines.  The stored
    path stays exact, since the PR bridge anchors comments by it (codex-1)."""
    v = normalize_verdict({"verdict": "request_changes", "summary": "s", "findings": [
        {"file": "src/a\n.py", "line": 3, "severity": "high", "comment": "c",
         "also": {"file": "docs/two  spaces.md", "line": 4}}]})
    f = {**v["findings"][0], "id": "codex-1"}
    assert f["file"] == "src/a\n.py" and f["also"] == {"file": "docs/two  spaces.md", "line": 4}
    assert worker.location(f) == "src/a\\n.py:3 (also docs/two  spaces.md:4)"
    lead = confirm_lead("codex", "h" * 40, {"codex-1": f})
    assert "- codex-1 [high] src/a\\n.py:3 (also docs/two  spaces.md:4): c" in lead
    assert "src/a\\n.py:3" in worker.head_location(f, {})


def test_the_follow_up_format_prefills_the_earlier_list():
    """codex on #223, #264, #268: it rebuilt the "earlier" list by hand."""
    text = verdict_format({"codex-1": {"id": "codex-1"}, "codex-4": {"id": "codex-4"}}, brief=True)
    template = re.search(r"in an \"earlier\" list, one entry each:\n(.*)\n", text)[1]
    assert [e["id"] for e in json.loads(template)] == ["codex-1", "codex-4"]
    assert "Prior low findings need no entry, whether fixed or still present." in text  # #313
    # Left as it is, the placeholder status settles nothing.
    v = normalize_verdict({"verdict": "approve", "summary": "s", "earlier": json.loads(template)})
    assert v["earlier"] == []
    assert '"earlier" list, one entry each' not in verdict_format({})


def test_a_follow_up_lead_bounds_the_kept_findings_text():
    """codex-7 on #222: findings kept with new text were quoted in full with no total cap."""
    prior = {f"codex-{i}": {"id": f"codex-{i}", "severity": "high", "file": "a.py", "line": i,
                            "comment": f"{'x' * 3999}{i}"} for i in range(1, 6)}
    lead = confirm_lead("codex", "h" * 40, prior, kept=set(prior))
    assert sum(map(len, re.findall("x{50,}", lead))) <= worker.EARLIER_TEXT_CAP
    assert lead.count("… (cut short)") == 3 and all(f"- {fid} [high]" in lead for fid in prior)
    # One under the cap is still whole, and since #330 so is a short one not kept.
    lead = confirm_lead("codex", "h" * 40, {**prior, "codex-9": {**prior["codex-1"], "comment": "One. Two."}},
                        kept={"codex-1"})
    assert prior["codex-1"]["comment"] in lead and "a.py:1: One. Two.\n" in lead


def test_a_reviewers_first_pass_is_not_announced_as_a_follow_up(env, no_spawn):
    """From #250: a later reviewer's first pass, at a follow-up's head, was "Review follow-up
    requested from ..."."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review(None, str(repo), base, h1, reviewers=["codex", "antigravity"])["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()  # codex asks for changes
    h2 = commit("two\n")
    claude.request_review(None, str(repo), base, h2, prev_head_commit_id=h1, reviewers=["codex", "antigravity"],
                          thread=tid)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    notices = [m["body"] for m in bus.history(tid)["messages"] if m["kind"] == "status" and "requested from" in m["body"]]
    assert notices == [f"Review requested from codex at head {h1[:12]}.",
                       f"Review requested from antigravity at head {h2[:12]}."]


def test_a_resumed_pass_that_runs_commands_is_told_its_directory_moved(env, no_spawn, monkeypatch):
    """codex-1 on #257: the moved note read as optional, and a pass that may run commands had none."""
    opt_in(env)
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h1 = commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    assert "has moved" not in calls(env)[-1]["prompt"]
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    c = calls(env)[-1]
    assert "resume" in c["argv"] and c["cwd"].startswith(str(snapshot.work_root() / tid) + os.sep)
    # Since #304 the copy's one line at the top says so, as what it is: a writable copy; since #321
    # alone under the head, the rest of the Commands block (#311) after the diff.
    # Since #339 in the short block at the top.
    assert f"this pass's writable copy of the new head (the same relative paths; your\n  earlier pass's are gone):\n  {c['cwd']}\n" in c["prompt"]
    # It starts there (`codex exec -C`), so it is no longer told to pass a workdir (codex in #276, #280).
    assert "-C" in c["argv"] and c["argv"][c["argv"].index("-C") + 1] == c["cwd"] and "workdir" not in c["prompt"]


def test_a_revised_proposal_says_what_changed_and_a_vote_can_keep_backing_one():
    """From #234 and #268's discussions."""
    assert 'starts with one short line on what changed from the proposal it revises' in prompts.LATER
    assert "vote agree on it again and\nput your answers in that vote's reasons" in prompts.LATER
    prompts.LATER.format(round=2, max_rounds=3, since="", transcript="", standings="", participants="")


def test_doctor_stops_its_mcp_config_scan_at_double_dash(env, passive, capsys):  # noqa: F811
    """antigravity-5 on #214: an --mcp-config after "--" is positional, not an option."""
    set_config(env, peers={"claude": {"args": ["--", "--mcp-config=x.json"]}})
    rep = json.loads(run(capsys, "--agent", "claude", "--repo", str(env["repo"]), "--json")[1])
    assert rep["agents"]["claude"]["mcp_isolation"]["status"] == "inconclusive"
    # A "--" an agent-bus flag takes as its value, which the turn strips with it (codex-2).
    set_config(env, peers={"claude": {"args": ["--settings", "--", "--mcp-config=x.json"]}})
    rep = json.loads(run(capsys, "--agent", "claude", "--repo", str(env["repo"]), "--json")[1])
    assert rep["agents"]["claude"]["mcp_isolation"]["status"] == "waived"
    set_config(env, peers={"claude": {"args": ["--mcp-config=x.json", "--"]}})
    rep = json.loads(run(capsys, "--agent", "claude", "--repo", str(env["repo"]), "--json")[1])
    assert rep["agents"]["claude"]["mcp_isolation"]["status"] == "waived"


def test_agy_isolation_check_reports_a_config_file_that_isnt_utf8(env):
    """antigravity-6 on #214: a UnicodeDecodeError escaped check_isolation."""
    (env["agy"] / "mcp_config.json").write_bytes(b'{"mcpServers": {"\xff": {}}}')
    with pytest.raises(PeerSetupError, match="can't read .*mcp_config.json"):
        adapter("antigravity", cfg.Config.load()).check_isolation()



def test_a_first_review_prompt_starts_with_a_short_block(env, no_spawn, monkeypatch):
    """codex in #281 and #282: the operative instructions were hard to spot in a long prompt."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("one\n")
    monkeypatch.setenv("FAKE_APPROVE", "codex,antigravity")
    tid = Service(bus, HUMAN).request_review(None, str(repo), base, head, reviewers=["codex", "antigravity"])[
        "thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    by = {c["agent"]: c["prompt"] for c in calls(env)}
    for agent, where in (("codex", prompts.FIRST_WHERE_CWD), ("antigravity", prompts.FIRST_WHERE_PATHS)):
        p = by[agent]
        block = p[p.index("This pass, in short:"):p.index("Changed files in this change:")]
        # The verdict's format only at the end (#298): the block points there.
        # Since #325 with a compact example that points there.
        assert f"\n- Copy: the head's read-only copy (its files at the same relative paths, with no untracked or\n  ignored files){where}:\n" in block and "- Verdict: end your reply with one " \
            "JSON object, e.g.\n  " + verdict_skeleton([]) + "\n" in block and "for a whole file" not in block
        assert ("- Output:" in block) == (agent == "codex")  # only a shell's output is cut short
        assert "time limit" not in p  # said once, in the block


def test_the_follow_up_format_shows_a_kept_entry_and_how_to_settle_a_pre_existing_finding():
    """codex in #272, #276 and #282: when "note" alone is enough, and how to settle a finding
    accepted as pre-existing, since "withdrawn" read as only for a removed feature."""
    text = verdict_format({"codex-2": {"id": "codex-2"}})
    kept = json.loads(re.search(r"give the new ones on the entry: (.*)\n", text)[1])
    assert kept["id"] == "codex-2" and kept["status"] == "still_blocking" and {"comment", "line"} <= set(kept)
    assert '"withdrawn": the feature that introduced it was removed, or you\nnow judge it pre-existing or wrong' in text
    # Since #393 the checklist after the example says where such a note goes.
    # By case since #432.
    assert ('- Withdrawn as pre-existing but kept as a note: both, its "withdrawn" entry in "earlier" and, in\n'
            '  "findings", its "id" with "pre_existing": true.') in text
    # Settled that way, it approves, and the finding stays as a pre-existing note with its id.
    prior = {"codex-2": {"id": "codex-2", "file": "a.py", "line": 3, "severity": "high", "comment": "c"}}
    v = worker.settle_earlier(normalize_verdict({
        "verdict": "approve", "summary": "s", "earlier": [{"id": "codex-2", "status": "withdrawn", "note": "In base."}],
        "findings": [{"id": "codex-2", "file": "a.py", "line": 3, "severity": "high", "comment": "c",
                      "pre_existing": True}]}), prior)
    assert worker.settlement_problem(v, prior) is None and worker.verdict_problem(v) is None
    assert [(f["id"], f["pre_existing"]) for f in v["findings"]] == [("codex-2", True)]
