"""#393 (settled with codex in t-170193 P4): a long one-line change is shown cut to the change,
with where to read the line whole, and on an interdiff a long run of lines added to a changed data
file is collapsed to its first lines and the rest's range in the head's copy.  Nothing a reviewer
can't read in the copy is hidden: every changed character, every removed line and code files stay."""
import os
import subprocess

from agent_bus import config as cfg
from agent_bus.service import Service
from agent_bus.snapshot import Snapshot
from agent_bus.worker import (DATA_HEAD, DATA_LINES, HEAD_READABLE_LINE, LONG_LINE, Diff, Worker, collapse_data_runs,
                              compact_long_lines)
from test_review_rounds import calls, git_repo, run_job
from test_reviewer_friction import verdict

EXPR = ('expr: sum(rate(http_requests_total{job="api",code=~"5.."}[5m])) by (instance) / sum(rate('
        'http_requests_total{job="api"}[5m])) by (instance) > 0.05 and on(instance) up{job="api"} == 1 unless '
        'on(instance) maintenance{job="api",env="prod",team="sre"} == 1 or vector(0) > 1')
NEW = EXPR.replace("> 0.05", "> 0.10")


def snap(*files):
    return Snapshot(head="h" * 40, path="/copy", mode="full", files=sorted(files))


def section(path, body, header="@@ -3,3 +3,3 @@ groups:"):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{header}\n{body}"


def pair(old=EXPR, new=NEW):
    return f"   - alert: X\n-    {old}\n+    {new}\n     for: 5m\n"


def test_a_long_one_line_change_is_cut_to_the_change():
    diff = section("rules.yml", pair())
    out = compact_long_lines(diff, snap("rules.yml"))
    assert out == section("rules.yml", (
        "   - alert: X\n"
        '-[agent-bus: 108 unchanged characters]otal{job="api"}[5m])) by (instance) > 0.05 and on(instance) '
        'up{job="api"} == 1 unl[agent-bus: 83 unchanged characters]\n'
        '+[agent-bus: 108 unchanged characters]otal{job="api"}[5m])) by (instance) > 0.10 and on(instance) '
        'up{job="api"} == 1 unl[agent-bus: 83 unchanged characters]\n'
        "[agent-bus: the two lines above are cut to their change; the added line is line 4 of rules.yml in the "
        "head's copy]\n"
        "     for: 5m\n"))


def test_only_long_isolated_readable_pairs_are_cut():
    s = snap("rules.yml")
    # Short lines; a pair inside a longer run of changes; a pair next to "\ No newline".
    short = section("rules.yml", " a\n-x = 1\n+x = 2\n b\n")
    run = section("rules.yml", f"-    {EXPR}\n-    {EXPR}\n+    {NEW}\n+    {NEW}\n")
    run2 = section("rules.yml", f"-    {EXPR}\n+    {NEW}\n+    two\n")
    eof = section("rules.yml", f"-    {EXPR}\n+    {NEW}\n\\ No newline at end of file\n")
    # A replacement with little in common saves too little; a file the copy lacks has no line to read.
    unlike = section("rules.yml", f"-    {EXPR}\n+    {'y' * 300}\n")
    for d in (short, run, run2, eof, unlike):
        assert compact_long_lines(d, s) == d
    assert compact_long_lines(section("rules.yml", pair()), snap()) == section("rules.yml", pair())
    # An added line a reviewer's read can't return whole stays as it is.
    huge = "x" * HEAD_READABLE_LINE
    big = section("rules.yml", pair(huge + "a", huge + "b"))
    assert compact_long_lines(big, s) == big
    # Code too: nothing is hidden, the cut text is the same on both lines.
    code = section("src/a.py", pair())
    assert "[agent-bus: 108 unchanged characters]" in compact_long_lines(code, snap("src/a.py"))
    # A removed line that reads like a header ("--- x", an SQL comment) is still a change line.
    sql = section("q.sql", f" a\n---{EXPR}\n+--{NEW}\n b\n")
    assert "cut to their change" in compact_long_lines(sql, snap("q.sql"))
    assert len(EXPR) >= LONG_LINE


def added(n, path="dash/d.json", new=False):
    head = (f"diff --git a/{path} b/{path}\n" + ("new file mode 100644\n--- /dev/null\n" if new else f"--- a/{path}\n")
            + f"+++ b/{path}\n@@ -10,3 +10,{n + 2} @@\n {{\n" + ("" if new else '-  "old": 1,\n'))
    return head + "".join(f'+  "k{i}": {i},\n' for i in range(n)) + " }\n"


def test_a_long_added_run_in_a_changed_data_file_is_collapsed():
    out = collapse_data_runs(added(200), snap("dash/d.json"))
    # Headers, context and the removed line stay.
    assert out.startswith('diff --git a/dash/d.json b/dash/d.json\n--- a/dash/d.json\n+++ b/dash/d.json\n'
                          '@@ -10,3 +10,202 @@\n {\n-  "old": 1,\n+  "k0": 0,\n')
    assert out.count('\n+  "k') == DATA_HEAD and '+  "k11": 11,\n' in out
    assert out.endswith("[agent-bus summary: 188 more added lines not shown: lines 23-210 of dash/d.json in the head's copy]\n }\n")


def test_what_a_collapse_leaves_alone():
    s = snap("dash/d.json", "src/gen.py", "tests/fixtures/helper.py")
    for d in (added(DATA_LINES), added(200, new=True), added(200, "src/gen.py"),
              # codex's caveat: a source file among fixtures is code.
              added(200, "tests/fixtures/helper.py")):
        assert collapse_data_runs(d, s) == d
    assert collapse_data_runs(added(200), snap()) == added(200)  # not in the copy
    long = added(200).replace('"k5": 5', '"k5": "' + "x" * HEAD_READABLE_LINE + '"')
    assert collapse_data_runs(long, s) == long  # a line a reviewer can't read whole


def test_a_collapse_never_makes_the_diff_longer(env):
    """codex-1 of t-682e0c: a run over DATA_BYTES only in its first lines, whose note would be
    longer than the rest, stays whole, so a diff that fit max_diff_bytes still does and keeps
    the removed line after it."""
    path = "dash/d.json"
    diff = (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,3 +1,15 @@\n {{\n"
            + "".join(f'+  "k{i}": "{"x" * 2_000}",\n' for i in range(DATA_HEAD)) + '+  "z": 1,\n }\n'
            + '@@ -40,2 +52,1 @@\n a\n-  "gone": 1,\n')
    assert collapse_data_runs(diff, snap(path)) == diff
    w = worker(env)
    w.config.max_diff_bytes = len(diff.encode())
    shown = w.summarize_data(w.cap_diff(diff), snap(path), interdiff=True)
    assert '-  "gone": 1,' in shown and "truncated" not in shown


def worker(env):
    w = Worker.__new__(Worker)
    w.config = cfg.Config.load()
    return w


def test_summarize_data_collapses_only_an_interdiff_and_keeps_the_usage_text(env):
    w = worker(env)
    diff = w.cap_diff(added(200) + section("rules.yml", pair()))
    s = snap("dash/d.json", "rules.yml")
    first = w.summarize_data(diff, s)
    assert "more added lines not shown" not in first and "cut to their change" in first
    assert first.plain == diff.raw and first.raw == diff.raw and first.overview == diff.overview
    inter = w.summarize_data(diff, s, interdiff=True)
    assert "more added lines not shown" in inter and "cut to their change" in inter
    plain = w.cap_diff(section("src/a.py", " a\n-x = 1\n+x = 2\n"))
    assert w.summarize_data(plain, snap("src/a.py"), interdiff=True) is plain


def test_a_follow_up_shows_the_cut_line_and_the_collapsed_run(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, _ = git_repo(repo)
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")

    def commit(files):
        for name, text in files.items():
            (repo / name).write_text(text)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=genv)
        subprocess.run(["git", "commit", "-qm", "c"], cwd=repo, check=True, env=genv)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                              text=True).stdout.strip()

    rows = lambda n: "{\n" + "".join(f'  "k{i}": {i},\n' for i in range(n)) + "}\n"  # noqa: E731
    h1 = commit({"rules.yml": f"groups:\n  - alert: X\n    {EXPR}\n    for: 5m\n", "d.json": rows(3)})
    claude = Service(bus, "claude", bus.register_session("claude"))
    monkeypatch.setenv("FAKE_REPLY_CODEX", verdict("approve"))
    tid = claude.request_review("codex", str(repo), base, h1)["thread"]["id"]
    run_job(bus, tid)
    h2 = commit({"rules.yml": f"groups:\n  - alert: X\n    {NEW}\n    for: 5m\n", "d.json": rows(300)})
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    prompt = calls(env)[-1]["prompt"]
    assert "Interdiff since the head you last reviewed" in prompt
    assert ("[agent-bus: the two lines above are cut to their change; the added line is line 3 of rules.yml in the "
            "head's copy]") in prompt
    assert "+[agent-bus: 108 unchanged characters]" in prompt and NEW not in prompt
    assert "[agent-bus summary: 285 more added lines not shown: lines 17-301 of " in prompt
    assert '+  "k14": 14,' in prompt and '+  "k15": 15,' not in prompt
    # The first pass had the whole new data file, a short one.
    assert '+  "k2": 2,' in calls(env)[0]["prompt"]


def test_a_diff_wrapper_keeps_plain_optional():
    assert Diff("x", "").plain is None
