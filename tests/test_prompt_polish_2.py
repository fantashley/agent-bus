"""#196, #202: an outline of the long changed Python files and a usages block for a discussion,
for a peer that can't search; builtin types' methods are generic words."""
import subprocess
import time

from agent_bus import prompts, snapshot, usages
from agent_bus.db import HUMAN
from agent_bus.service import Service

from test_review_rounds import calls, git_repo, run_job
from test_usage_defs import change


def _long(name: str, n: int = 100) -> str:
    """A Python file over usages.LONG_FILE characters: a function, a class with two methods,
    then filler functions."""
    head = (f"import os\n\n\ndef {name}(x):\n    return x\n\n\n@decorated\nclass Box:\n    size: int = 0\n\n"
            "    def open(self):\n        return 1\n\n    async def shut(self):\n        return 2\n")
    body = "".join(f"\n\ndef filler_{i}():\n    return '{'x' * 400}'\n" for i in range(n))
    return head + body


def test_a_long_changed_file_gets_an_outline_and_a_short_one_does_not(tmp_path):
    long = _long("first")
    assert len(long) > usages.LONG_FILE
    repo, head, diff = change(tmp_path, {"src/big.py": long, "src/small.py": "def tiny():\n    return 1\n"},
                              {"src/big.py": long.replace("return x\n", "return x + 1\n", 1),
                               "src/small.py": "def tiny():\n    return 2\n"})
    text, _, outside = usages.note(repo, head, diff)
    assert not outside
    out = text.split("Outline of the changed files too long to read whole")[1]
    line = next(x for x in out.split("\n") if x.startswith("  src/big.py: "))
    # Top-level definitions with their ranges (a decorator included), a class's methods in parentheses.
    assert line.startswith("  src/big.py: first 4-5; Box 8-16 (open 12-13, shut 15-16); filler_0 19-20; ")
    assert "small.py" not in out and text.endswith(usages.CLOSE)
    # With no copy of the head, it is marked as the other lines are.
    text, _, outside = usages.note(repo, head, diff, readable=frozenset())
    assert outside and "  src/big.py (not in the copy): first 4-5;" in text


def test_the_outline_is_capped_test_files_last(tmp_path, monkeypatch):
    files = {"tests/test_big.py": _long("t"), "src/a.py": _long("a"), "src/b.py": _long("b", 150)}
    repo, head, diff = change(tmp_path, files, {p: t.replace("return x\n", "return x + 1\n", 1)
                                                for p, t in files.items()})
    scopes = usages.pinned_python(repo, head, diff)
    lines, done = usages.outline(diff, scopes)
    assert done == ["src/a.py", "src/b.py", "tests/test_big.py"]
    assert all("more definitions" not in line for line in lines)
    # codex-4 of #211: a file with too many definitions for the room gets as many as fit, and a
    # count of the rest, all within OUTLINE_CHARS; none takes the room of those after it.
    head = len(lines[0]) + 1
    monkeypatch.setattr(usages, "OUTLINE_CHARS", head + len(lines[1]) + 1 + usages.COMPACT + 1_000)
    lines, done = usages.outline(diff, scopes)
    assert done == ["src/a.py", "src/b.py", "tests/test_big.py"]
    assert sum(len(x) + 1 for x in lines) <= usages.OUTLINE_CHARS
    near = " (the definitions nearest its changes; ... for those left out): "
    for line, name in zip(lines[1:], (f"src/a.py{near}a", f"src/b.py{near}b", f"tests/test_big.py{near}t")):
        assert line.startswith(f"  {name} 4-5; Box 8-16 (open 12-13, shut 15-16); filler_0 19-20")
        assert line.endswith(" more definitions]")
    # Cut inside or just after a class's methods: the list is closed; a file with no room is named.
    only = diff[:diff.index("diff --git a/src/b.py")]
    monkeypatch.setattr(usages, "OUTLINE_CHARS", head + usages.COMPACT + 151)
    lines, done = usages.outline(only, scopes)
    assert lines[1] == f"  src/a.py{near}a 4-5; Box 8-16 (open 12-13, shut 15-16) [+100 more definitions]"
    monkeypatch.setattr(usages, "OUTLINE_CHARS", head + usages.COMPACT + 135)
    lines, done = usages.outline(only, scopes)
    assert lines[1].startswith(f"  src/a.py{near}a 4-5; Box 8-16 (open 12-13) [+")
    monkeypatch.setattr(usages, "OUTLINE_CHARS", head + usages.COMPACT + 30)
    lines, done = usages.outline(diff, scopes)
    assert not done and lines[1:] == [
        "[... no room for the outline of 3 more files: src/a.py, src/b.py, tests/test_big.py]"]


def test_the_largest_changed_file_gets_the_definitions_nearest_its_changes(tmp_path):
    # t-88d8aa: worker.py, the last and largest changed file, was left out while files the change
    # didn't touch had whole outlines.
    big = _long("w", 400) + "\n\nclass Worker:\n" + "".join(
        f"\n    def step_{i}(self):\n        return 'STEP_{i}.'\n" for i in range(900))
    files = {"src/a.py": _long("a", 330), "src/worker.py": big,
             "src/lib.py": _long("helper", 300)}
    after = {"src/a.py": files["src/a.py"].replace("return x\n", "return helper(x)\n", 1),
             "src/worker.py": big.replace("'STEP_500.'", "helper(1)")}
    repo, head, diff = change(tmp_path, files, after)
    text, _, _ = usages.note(repo, head, diff)
    changed, other = text.split("Outline of the ")[1:]
    a, worker = changed.split("\n")[1:3]
    assert a.startswith("  src/a.py: a 4-5; ") and "more definitions" not in a
    assert worker.startswith("  src/worker.py (the definitions nearest its changes; ... for those left out): ...; Worker ")
    # The class, then its methods on both sides of the change, in file order; the list is closed.
    shown = worker.split(" (..., ")[1]
    assert ", step_499 " in shown and ", step_500 " in shown and ", step_501 " in shown
    assert "step_0 " not in shown and "step_899 " not in shown and ") [+" in shown
    # The files it doesn't change come after, in what is left of the same total.
    assert other.split("\n")[1].startswith("  src/lib.py: helper 4-5; ")
    total = len(changed) + len(other) + 2 * len("Outline of the ") - len(usages.CLOSE)
    assert total <= usages.OUTLINE_CHARS + usages.OTHER_OUTLINE_CHARS
    # A file cut short isn't one the session is taken to have.
    known = {}
    usages.note(repo, head, diff, known=known)
    assert "src/a.py" in known and "src/worker.py" not in known


def _scopes(n: int, name: str = "f"):
    return usages.PyScopes({}, [None], {}, {}, chars=50_000,
                           outline=tuple((f"{name}{i}", i * 3 + 1, i * 3 + 2, ()) for i in range(n)))


def _hunks(path: str, *lines: int) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n" + "".join(
        f"@@ -{n} +{n} @@\n-a\n+b\n" for n in lines)


def test_an_outlines_changes_leave_room_for_the_changed_files_after_it():
    # codex-1 on PR #459: a resumed session's delta took nearly all the room.
    was, now = _scopes(350, "definition_"), _scopes(800, "definition_")
    scopes = {("+", "src/a.py"): now, ("+", "src/b.py"): _scopes(400)}
    diff = _hunks("src/a.py", 2_000) + _hunks("src/b.py", 601)
    lines, done = usages.outline(diff, scopes, seen={"src/a.py": ("h" * 40, was.outline)}, budget=15_400)
    assert done == ["src/a.py", "src/b.py"] and sum(len(x) + 1 for x in lines) <= 15_400
    assert "f200 601-602" in lines[2] and len(lines[2]) > usages.SHORT_OUTLINE / 2


def test_the_nearest_definitions_are_found_fast_in_a_large_scattered_change():
    # codex-2 on PR #459: every definition against every hunk took 28 s for one such file.
    diff = _hunks("src/a.py", *range(60_000, 90_000, 3))
    t0 = time.monotonic()
    lines, _ = usages.outline(diff, {("+", "src/a.py"): _scopes(40_000)})
    assert time.monotonic() - t0 < 5
    assert "): ...; f19999 59998-59999; f20000 60001-60002; " in lines[1]


def test_a_longer_choice_of_definitions_never_makes_a_shorter_line():
    # codex-3 on PR #459: so the search for how many fit finds the most.
    pieces = [(f"{'fm'[i % 4 > 0]}{i} {i}-{i}", i % 4 > 0) for i in range(24)]
    order = sorted(range(24), key=lambda i: (abs(i // 4 - 3), i))
    sizes = [len(usages._outline_line("x.py", pieces, order[:n], near=True)) for n in range(1, 24)]
    assert sizes == sorted(sizes)


def test_builtin_type_methods_are_generic():
    # #207's debrief: a removed `.rstrip()` used a MAX_REMOVED slot.
    assert usages.mentioned(["`rstrip`, `lstrip`, `setdefault`, `fromkeys`, `drop_usage`"]) == ["drop_usage"]


def _discussion(env, question, evidence=None):
    """Antigravity's and codex's round-1 prompts in a new discussion: the ones with its file
    list and usages.  Not each one's last: when codex finishes round 1 first, antigravity also
    gets a round-2 turn, whose resumed prompt has neither (#317)."""
    bus = env["bus"]
    before = len(calls(env))
    tid = Service(bus, HUMAN).start_discussion(question, peers=["codex", "antigravity"], repo=str(env["repo"]),
                                               evidence=evidence)["thread"]["id"]
    run_job(bus, tid)
    by = {c["agent"]: c["prompt"] for c in calls(env)[before:] if "round 1, which is blind" in c["prompt"]}
    return by["antigravity"], by["codex"]


def test_a_discussion_shows_where_its_backticked_names_appear(env, no_spawn):
    """#202: a discussion peer with no search gets the usages of the names in backticks in the
    question and the evidence, at the checked-out commit."""
    repo = env["repo"]
    git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("def drop_usage(x):\n    return x\n\n\ndef caller():\n    return drop_usage(1)\n"
                                         "\n\ndef from_evidence():\n    return 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "m"], cwd=repo, check=True)
    rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    agy, codex = _discussion(env, "Should `drop_usage()` go?",
                             evidence=[{"title": "Note", "text": "See `from_evidence`, and `cfg.from()`."}])
    assert f"agent-bus searched commit {rev[:12]} (the repository's checked-out commit" in agy
    # Each hit with the definition it sits in (#212).
    assert ("drop_usage (2 hits in 1 file):\n  src/mod.py:1 (in drop_usage 1-2): def drop_usage(x):\n"
            "  src/mod.py:6 (in caller 5-6):") in agy
    assert "from_evidence (1 hit in 1 file):\n  src/mod.py:9 (in from_evidence 9-10): def from_evidence():" in agy
    assert "named in the thread's findings" not in agy and "\nfrom (" not in agy
    # Where they are defined too (codex-3 of #211).
    assert "Where these names are defined (first-last line):\n  drop_usage: src/mod.py:1-2\n  from_evidence: src/mod.py:9-10\n" in agy
    # Codex can search: no such block.
    assert "agent-bus searched commit" not in codex
    # Nothing in backticks: none.
    agy, _ = _discussion(env, "Which file?")
    assert "agent-bus searched commit" not in agy


def test_the_usages_reach_antigravity_whichever_peer_finishes_round_one_first(env, no_spawn, monkeypatch):
    """#317: with codex's proposal first, antigravity gets a round-2 turn as well; its round-1
    prompt still has the usages."""
    import threading

    from agent_bus.worker import Worker
    _repo_with_a_name(env)
    posted, real = threading.Event(), Worker.contribute

    def contribute(self, agent, prompt, *a, blind=False, **k):
        # Antigravity's blind turn starts only once codex's proposal is posted: P1 is codex's.
        if blind and agent == "antigravity":
            assert posted.wait(60)
        try:
            return real(self, agent, prompt, *a, blind=blind, **k)
        finally:
            if blind and agent == "codex":
                posted.set()
    monkeypatch.setattr(Worker, "contribute", contribute)
    agy, _ = _discussion(env, "Should `drop_usage()` go?")
    assert "agent-bus searched commit" in agy and "drop_usage (1 hit in 1 file)" in agy
    assert len([c for c in calls(env) if c["agent"] == "antigravity"]) == 2  # the round-2 turn happened


def _repo_with_a_name(env):
    repo = env["repo"]
    git_repo(repo)
    (repo / "m.py").write_text("def drop_usage():\n    return 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "m"], cwd=repo, check=True)
    return repo


def _usage_events(env):
    return [r["text"] for r in env["bus"]._all("SELECT text FROM events WHERE kind = 'usages'")]


def test_a_partial_clone_gets_no_discussion_search(env, no_spawn):
    """codex-1 of #211: git grep would fetch a partial clone's missing blobs."""
    repo = _repo_with_a_name(env)
    agy, _ = _discussion(env, "Should `drop_usage()` go?")
    assert "agent-bus searched commit" in agy
    # Any promisor or filter setting, whatever its value (codex-1 of #211).
    subprocess.run(["git", "config", "remote.origin.partialclonefilter", "blob:none"], cwd=repo, check=True)
    agy, _ = _discussion(env, "Should `drop_usage()` go?")
    assert "agent-bus searched commit" not in agy and "file list]" in agy
    assert any(e.startswith("no usage search for the discussion: a partial clone") for e in _usage_events(env))


def test_a_slow_discussion_search_does_not_hold_up_the_turns(env, no_spawn, monkeypatch):
    """codex-2 and codex-8 of #211: every peer's first turn waits for the search, so its git
    calls get little time in all, and each is killed when that is up."""
    import time

    from agent_bus import worker
    repo = _repo_with_a_name(env)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    with usages.time_limit(0):
        assert usages.search(str(repo), head, ["drop_usage"]) is None
    assert usages.search(str(repo), head, ["drop_usage"]).hits["drop_usage"]  # no limit outside
    # A git call that runs past the limit is killed.
    real = subprocess.Popen
    with monkeypatch.context() as m:
        m.setattr(usages.subprocess, "Popen", lambda *a, **k: real(
            ["sleep", "30"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        start = time.monotonic()
        with usages.time_limit(0.3):
            assert usages.search(str(repo), head, ["drop_usage"]) is None
        assert time.monotonic() - start < 5
    # The checks before the search are within the limit too (codex-9 of #211).
    calls = []
    real_check = snapshot.partial_clone
    monkeypatch.setattr(snapshot, "partial_clone", lambda repo, timeout=10: calls.append(timeout)
                        or real_check(repo, timeout))
    monkeypatch.setattr(worker, "DISCUSSION_SEARCH_S", 0.0)
    agy, codex = _discussion(env, "Should `drop_usage()` go?")
    assert "agent-bus searched commit" not in agy and codex and calls and calls[0] <= 0
    assert ("no usage search for the discussion: a partial clone, or its git configuration could not be read "
            "in time") in _usage_events(env)
    monkeypatch.setattr(worker, "DISCUSSION_SEARCH_S", 120.0)  # room on a busy runner (#304)
    agy, _ = _discussion(env, "Should `drop_usage()` go?")
    assert "agent-bus searched commit" in agy and 0 < calls[-1] <= 120


def test_a_qualified_name_is_defined_by_its_last_part_its_qualifiers_file_first(env, no_spawn):
    """codex-3 of #211: `snapshot.ensure()` is searched as written, and its definition found."""
    repo = env["repo"]
    git_repo(repo)
    (repo / "a.py").write_text("def ensure():\n    return 0\n")
    (repo / "snapshot.py").write_text("def ensure():\n    return 1\n")
    (repo / "b.py").write_text("import snapshot\nsnapshot.ensure()\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "m"], cwd=repo, check=True)
    agy, _ = _discussion(env, "Where is `snapshot.ensure()`?")
    assert "snapshot.ensure (1 hit in 1 file):\n  b.py:2: snapshot.ensure()" in agy
    assert "Where these names are defined (first-last line):\n  ensure: snapshot.py:1-2, a.py:1-2\n" in agy


def test_resumed_follow_ups_keep_a_changed_severity_in_full():
    """codex-5 of #211: under self_hosted_prompts, a head whose SEVERITY differs from the
    installed one gets it in full, not the installed brief."""
    from agent_bus import headprompts
    from agent_bus.worker import severity_brief
    assert severity_brief() == prompts.SEVERITY_BRIEF
    with headprompts.using(headprompts.Active(texts={"SEVERITY": "Changed rules."})):
        assert severity_brief() == "Changed rules."
    with headprompts.using(headprompts.Active(texts={"SEVERITY": prompts.SEVERITY})):
        assert severity_brief() == prompts.SEVERITY_BRIEF
