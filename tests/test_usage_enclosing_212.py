"""#212: a usage hit in a Python file says which function or class it sits in, with that
definition's lines, so a reviewer with no search reads the caller in one slice rather than
walking back to where it starts."""
from agent_bus import usages

from test_usage_defs import change

LIB = "def target(x):\n    return x\n"

CALLER = '''import functools

LIMIT = target(0)


class Worker:
    kind = target(1)

    @functools.cache
    def run(self):
        def inner():
            return target(2)
        return inner()
'''


def test_what_a_line_sits_in():
    sc = usages.py_scopes(CALLER)
    assert sc.enclosing(3) is None  # module level
    assert sc.enclosing(7) == ("Worker", 6, 13)  # in the class, not in a method
    # The outermost function, decorators included: a nested helper's line is its method's.
    assert sc.enclosing(9) == sc.enclosing(12) == ("run", 9, 13)
    assert sc.enclosing(0) is None and sc.enclosing(99) is None


def test_a_hit_says_what_it_sits_in(tmp_path):
    before = {"src/lib.py": LIB, "src/caller.py": CALLER, "README.md": "Call `target` first.\n"}
    after = dict(before, **{"src/lib.py": LIB.replace("return x", "return x + 1")})
    repo, head, diff = change(tmp_path, before, after)
    text, _, _ = usages.note(repo, head, diff)
    assert usages.IN_LEGEND in text
    assert "  src/caller.py:3: LIMIT = target(0)\n" in text
    assert "  src/caller.py:7 (in Worker 6-13): kind = target(1)\n" in text
    assert "  src/caller.py:12 (in run 9-13): return target(2)\n" in text
    # The changed file's own hit, parsed once already for its scopes.
    assert "  src/lib.py:1 (in target 1-2): def target(x):\n" in text
    assert "  README.md:1: Call `target` first.\n" in text


def test_no_legend_without_a_python_hit():
    hits = {"where": [("README.md", 3, "where")]}
    text = usages.render(usages.Usages(names=["where"], hits=hits), enclosing=lambda p, ln: None)
    assert usages.IN_LEGEND not in text
    assert usages.IN_LEGEND not in usages.render(usages.Usages(names=["where"], hits={"where": [("a.py", 1, "x")]}))


def _scopes(spans):
    """An enclosing() for ``spans`` ({path: [(name, first, last)]}) that records what it was asked."""
    asked = []

    def lookup(path, ln):
        asked.append(path)
        return next(((n, a, b) for n, a, b in spans.get(path, ()) if a <= ln <= b), None)
    return lookup, asked


def test_another_caller_comes_before_more_lines_of_one():
    # t-5008fe: the caller in _review_round was hidden in "[+37 more]" behind more lines of
    # the first function and the test files' first lines.
    hits = ([("src/worker.py", ln, "x") for ln in range(10, 50)] + [("src/worker.py", 300, "x")]
            + [(f"tests/test_{i}.py", 5, "x") for i in range(3)])
    lookup, _ = _scopes({"src/worker.py": [("helper", 1, 60), ("_review_round", 280, 400)],
                         "tests/test_0.py": [("test_it", 1, 9)]})
    text = usages._lines_at(hits, lambda p: p, enclosing=lookup)
    assert text.startswith("src/worker.py:10,")
    assert ", 300 (in _review_round 280-400); tests/test_0.py:5 (in test_it 1-9); tests/test_1.py:5" in text
    assert "(in helper 1-60)" in text and text.endswith(" more]")
    # Without what the lines sit in, as before: more lines of the first file once every file has one.
    plain = usages._lines_at(hits, lambda p: p)
    assert plain.startswith("src/worker.py:10,11,") and "300" not in plain and "tests/test_2.py:5" in plain


def test_a_file_left_out_is_never_parsed():
    hits = [(f"src/m{i}.py", 1, "x") for i in range(40)]
    lookup, asked = _scopes({})
    text = usages._lines_at(hits, lambda p: p, enclosing=lookup)
    shown = text.split(" [+")[0].count(".py:")
    assert 0 < shown < 40 and len(set(asked)) == shown


def test_a_changed_test_file_still_starts_a_very_common_names_line():
    hits = [("src/busy.py", ln, "x") for ln in range(1, 120)] + [("tests/test_changed.py", 4, "x")]
    lookup, _ = _scopes({"tests/test_changed.py": [("test_x", 2, 8)]})
    text = usages.render(usages.Usages(names=["where"], hits={"where": hits}), changed={"tests/test_changed.py"},
                         enclosing=lookup)
    assert "; first at tests/test_changed.py:4 (in test_x 2-8); src/busy.py:1" in text


def test_the_legend_and_ranges_stay_within_the_budget():
    names = [f"name_{i}" for i in range(12)]
    hits = {n: [(f"src/f{j}.py", 10 * j + 1, "call(" * 30) for j in range(8)] for n in names}
    lookup, _ = _scopes({f"src/f{j}.py": [(f"function_number_{j}", 1, 500)] for j in range(8)})
    text = usages.render(usages.Usages(names=names, hits=hits), enclosing=lookup)
    body = text.split("\n", 1)[1].split("No room for these")[0]
    assert body.startswith(usages.IN_LEGEND + "\n") and len(body) <= usages.MAX_CHARS


def test_a_location_never_yields_to_its_range():
    # codex-1 of #233: the busiest file's first line fits but not with a long function's range.
    long_name = "f" * 55
    hits = [("src/jobs/background_workers.py", ln, "x") for ln in range(1, 111)] + [("src/util.py", 1, "x")]
    lookup, _ = _scopes({"src/jobs/background_workers.py": [(long_name, 1, 200)]})
    text = usages.render(usages.Usages(names=["where"], hits={"where": hits}), enclosing=lookup)
    assert "; first at src/jobs/background_workers.py:1" in text and long_name not in text


def test_a_changed_files_range_doesnt_go_over_the_room():
    # codex-2 of #233: only the changed file's location goes over the room, not its range.
    long = "src/" + "x" * 90 + ".py"
    hits = [("src/busy.py", ln, "x") for ln in range(1, 110)] + [(long, 3, "x")]
    u = usages.Usages(names=["where"], hits={"where": hits})
    lookup, _ = _scopes({long: [("g" * 55, 1, 9)]})
    with_ranges = usages.render(u, changed={long}, enclosing=lookup)
    assert f"; first at {long}:3 [+" in with_ranges and "g" * 55 not in with_ranges


def test_the_files_read_are_those_most_likely_shown(tmp_path, monkeypatch):
    # codex-3 of #233: the budget goes to the files a name with room first lists (a changed
    # definition before a mention searched ahead of it, listed hits before tails), and
    # antigravity-1: in one batch, a blob two paths share read and parsed once.
    files = {f"src/{c}.py": f"def {c}():\n    x = 1\n" for c in "abcde"}
    repo, head, _ = change(tmp_path, {}, {**files, "src/copy.py": files["src/b.py"]})
    u = usages.Usages(names=["seen_x", "own_y"],
                      hits={"seen_x": [("src/a.py", 2, "x")],
                            "own_y": [("src/b.py", 2, "y")] * 1 + [(f"src/{c}.py", 2, "y") for c in "cdee"] * 2
                            + [("src/copy.py", 2, "y")]},
                      terms={"seen_x": usages.Term("seen_x", "mentioned"), "own_y": usages.Term("own_y")})
    order = usages._needed_paths(u)
    assert order == ["src/b.py", "src/c.py", "src/d.py", "src/e.py", "src/a.py", "src/copy.py"]
    calls = []
    real = usages._cat
    monkeypatch.setattr(usages, "_cat", lambda *a: calls.append(a[2][0]) or real(*a))
    parsed = []
    real_parse = usages.py_scopes
    monkeypatch.setattr(usages, "py_scopes", lambda text: parsed.append(text) or real_parse(text))
    lookup = usages.enclosing(repo, head, order, budget=len(files["src/b.py"]) * 3)
    assert len(calls) == 2 and parsed == []  # sizes, then the blobs; nothing parsed yet
    assert lookup("src/b.py", 2) == ("b", 1, 2) and lookup("src/copy.py", 2) == ("b", 1, 2) and len(parsed) == 1
    assert lookup("src/d.py", 2) == ("d", 1, 2) and lookup("src/a.py", 2) is None  # a.py was past the budget


def test_the_ranges_never_push_the_changed_definitions_over_the_budget():
    # codex-2 of #233: a changed definition's one-line form is shown even over the room, so
    # that form is the one without ranges; a range only takes room there is.
    names = [f"changed_def_{i}" for i in range(10)]
    paths = [f"src/{'p' * 50}/caller_{j}.py" for j in range(6)]
    u = usages.Usages(names=names, hits={n: [(p, 11, "x") for p in paths] for n in names})
    lookup, _ = _scopes({p: [("enclosing_function_name_26", 1, 400)] for p in paths})
    tight = usages.render(u, limit=len(usages.IN_LEGEND) + 50, enclosing=lookup)
    assert "(in enclosing" not in tight and tight.count(": not listed, for space; at src/") == 10
    assert tight.replace(usages.IN_LEGEND + "\n", "") == usages.render(u, limit=50)
    # With room, the ranges are there.
    assert "(in enclosing_function_name_26 1-400)" in usages.render(u, enclosing=lookup)


def test_a_very_common_names_busiest_files_are_read_first():
    # codex-3 of #233: its line starts at the changed files, then the busiest; those are read
    # before the rest of its hits.
    hits = [(f"src/one_{i}.py", 1, "x") for i in range(5)] + [("src/z.py", ln, "x") for ln in range(1, 149)]
    u = usages.Usages(names=["where"], hits={"where": hits})
    assert usages._needed_paths(u)[0] == "src/z.py"
    assert usages._needed_paths(u, {"src/one_3.py"})[:2] == ["src/one_3.py", "src/z.py"]
