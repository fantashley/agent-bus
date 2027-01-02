"""#499 (agreed by Claude, Codex and Antigravity in t-d7d1b7): the usage index is short on common
words without hiding the names reviewers asked for (#186, #212, #299)."""
import time
from pathlib import Path

import pytest

from agent_bus import usages
from test_usage_defs import change, commit


def diff(path, *added, removed=(), head=""):
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,{len(removed)} +1,{len(added)} @@ {head}\n"
            + "".join(f"-{l}\n" for l in removed) + "".join(f"+{l}\n" for l in added))


def names(d, *kinds, mention=None):
    return [t.pattern for t in usages.terms(d, mention) if not kinds or t.kind in kinds]


# ------------------------------------------------------------- comments (rule 1)

def test_trailing_comments_do_not_introduce_symbols():
    nil = "\tif cfg.apple != nil { // a nil *Client in the interface would not be nil"
    assert "would" not in names(diff("main.go", nil))  # t-b4b7d0
    assert "would" not in names(diff("main.go", "\tx := 1", head=nil))
    assert usages._defs("type Row struct { // a struct here", "a.go") == ["Row"]
    assert not usages._defs("SELECT 1; -- type foo", "q.sql") and not usages._defs("x = 1  # class Foo", "a.py")
    assert usages._defs("/* type Old */ type New struct {", "a.go") == ["New"]
    assert "gone_by" not in names(diff("a.go", "\tx := 1 // e.g. y.gone_by"), "read")
    assert "host_told" not in usages._added(diff("a.go", "\tx := 1 // host_told"))


@pytest.mark.parametrize("path,line,kept", [
    ("a.go", 'x := "http://a // b" // c', 'x := "http://a // b" '),
    ("a.go", "get(https://e.com/a) // c", "get(https://e.com/a) "),
    ("a.ts", "a /* b */ c // d /* e", "a         c "),
    ("a.ts", "a /* b // c */ d", "a              d"),
    ("a.ts", "a // b /* c", "a "),
    ("a.nix", "a // { inherit b; } # c", "a // { inherit b; } "),
    ("a.sh", 'echo "${x#y}" ${x#y} $# # c', 'echo "${x#y}" ${x#y} $# '),
    ("a.py", "x = a // b#c", "x = a // b"),
    ("a.sql", "SELECT '--' -- c", "SELECT '--' "),
    # A quote or a URL in a comment hides nothing after it (codex-1).
    ("a.go", "/* see https://e.com*/ type Row struct {}", " " * 22 + " type Row struct {}"),
    ("a.ts", "/* don't */ run_it()", "            run_it()"),
    # Each language's own (codex-2, codex-3).
    ("a.nix", "x = /* type Ghost */ pkgs.a; # c", "x =                  pkgs.a; "),
    ("a.nix", "// { x = lib.myHelper; }", "// { x = lib.myHelper; }"),
    ("a.nix", " * type Ghost or cfg.hidden_name or fake_call()", ""),  # codex-9
    ("a.rb", "x=1# c foo.bar()", "x=1"),
    ("a.sh", 'echo "ok"#literal; name=value', 'echo "ok"#literal; name=value'),
    ("a.sh", "run_it;# c", "run_it;"),
    ("a.go", " * see cfg.hidden_name for more", ""),
    ("a.go", "default:// type Ghost is nil", "default:"),  # a label, no URL (antigravity-3)
])
def test_only_comments_are_cut(path, line, kept):
    assert usages._uncomment(line, path) == kept


@pytest.mark.parametrize("line", ["/*" * 200_000, '"' * 300_000, "a //b " * 100_000, "# " * 200_000, "-- " * 100_000,
                                  "async(()" * 50_000, "for " * 100_000, "SELECT " * 60_000, "a://" * 100_000])
def test_a_long_line_is_read_once(line):
    start = time.monotonic()
    for path in ("a.ts", "a.go", "a.sql", "a.nix", "a.sh"):
        usages._keywords(usages._code(line, path), path)
    for run in (line, 'f"' + "{" * 200_000, 'f"' + "{a}" * 60_000, 'f"{' * 60_000):
        usages._runs(run, "a.py")
    assert time.monotonic() - start < 4


def test_a_string_key_before_a_comment_is_still_read():
    assert "host_told" in names(diff("a.py", 'x = row["host_told"]  # row["other_key"]'), "read")
    assert "other_key" not in names(diff("a.py", 'x = row["host_told"]  # row["other_key"]'), "read")


# ------------------------------------------------------------- keywords (rule 2)

def test_language_keywords_do_not_consume_callee_slots():
    go = diff("a.go", "\tdefer func() { addOnce(ctx) }()", "\tq := `SELECT id WHERE (a) AND (b) IN (c)",
              "\t\tVALUES (1) OR EXISTS (x) AS (y)`", "\tx.where(1)")
    assert usages.callees(go) == ["addOnce", "where"]
    assert usages.callees(diff("q.sql", "select f_one(a) where (b) in (c) and exists (d)")) == ["f_one"]
    assert usages.callees(diff("a.ts", "const f = async (x) => load_all(x); switch (x) {")) == ["load_all"]
    # Another language's own names: a function called so, and a C macro in capitals.
    assert usages.callees(diff("a.c", "where(x); CHECK(x); func(x);")) == ["where", "CHECK", "func"]


def test_a_word_that_is_also_a_name_is_kept_where_it_is_one(tmp_path):  # codex-4
    repo, head, d = change(tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 1\nCHECK(x)\nCOUNT (x)\n"})
    assert usages.callees(d, usages.pinned_python(repo, head, d)) == ["CHECK", "COUNT"]
    assert usages.callees(diff("a.ts", "async(x); of(y); CHECK(z)", "for (const a of (b)) go_on(a)")) == [
        "async", "of", "CHECK", "go_on"]
    assert usages.callees(diff("a.ts", "const f = async (x: A): B => 1")) == []
    assert usages.callees(diff("a.c", "new(x); catch(x); switch (x)")) == ["new", "catch"]


@pytest.mark.parametrize("path, line, called", [
    ("a.ts", "const f = async (x) => async(x)", ["async"]),
    ("a.ts", "for (const x of xs) of(x);", ["of"]),
    ("a.ts", "for (const x of of(y)) {", ["of"]),
    ("a.ts", "for await (const [a, b] of (xs)) {", []),
    ("a.go", "if level == MAX { CHECK(x) }", ["CHECK"]),
    ("a.ts", "CHECK (x)", ["CHECK"]),
    ("a.go", "WHERE id IN (", []),
    ("a.go", "AND NOT EXISTS (", []),
    ("a.go", "), live AS (", []),
    ("a.ts", "return IN (x)", ["IN"]),
    ("a.ts", "if (flag) IN (x)", ["IN"]),  # codex-13
    ("a.go", "VALUES ($1, count_up($2))", ["count_up"]),
])
def test_each_word_is_judged_where_it_is(path, line, called):  # codex-4 again
    assert usages.callees(diff(path, line)) == called


def test_a_nix_merge_and_a_doc_block_are_told_apart():  # codex-3
    d = diff("a.nix", "// { x = lib.myHelper; }")
    assert "myHelper" in usages._added(d) and "myHelper" in names(d, "read")
    assert "hidden_name" not in names(diff("a.go", " * see cfg.hidden_name for more"), "read")


def test_gos_standard_packages_are_not_the_projects():
    d = diff("a.go", "\tvar t time.Time = slog.Default(); u := row.TakenAt; log.Audit(u)")
    assert names(d, "read") == ["TakenAt"] and usages.callees(d) == ["Audit"]
    assert "Time" in names(diff("a.ts", "x = time.Time"), "read")


# ------------------------------------------------------------- plain words last (rule 3)

def test_ordinary_words_do_not_crowd_out_specific_symbols():
    words = ["settled", "Before", "person", "view", "another_one", "host"]
    specific = ["taken_by", "guestId", "HostRow", "max_age", "v2_key"]
    d = diff("a.ts", *(f"x = y.{w}" for w in words + specific))
    got = names(d, "read")
    assert got == ["another_one", *specific]
    # Not dropped: with room, a column by such a name is there (#186).
    assert "settled" in names(diff("a.ts", "x = y.settled", "x = y.taken_by"), "read")
    got = names(diff("a.ts", "x = 1"), "mentioned", mention=words + specific)
    assert got[:6] == ["another_one", *specific] and len(got) == usages.MAX_MENTIONED


def test_removed_plain_words_come_last_but_are_kept():  # #299
    d = diff("a.go", "x", removed=["\treport(whoever, like, would, view, guestKey)"])
    gone = [n for n, bound, _ in usages.removed_names(d)]
    assert gone[0] == "guestKey" and {"whoever", "view"} <= set(gone) and "would" not in gone


def test_a_parsed_files_plain_reference_is_kept(tmp_path):  # codex-5
    repo, head, d = change(tmp_path, {"a.py": "from b import *\n\n\ndef f():\n    return before\n"},
                           {"a.py": "from b import *\n\n\ndef f():\n    return None\n"})
    assert ("before", False, False) in usages.removed_names(d, usages.pinned_python(repo, head, d))


def test_the_definition_lookup_takes_identifiers_first(tmp_path):  # codex-6
    defs = lambda ns: "".join(f"function {n}() {{}}\n" for n in ns)
    words = [f"word{chr(97 + i)}" for i in range(20)]
    calls = [f"call_{i}" for i in range(19)]
    _, head, _ = change(tmp_path, {"lib.ts": defs([*words, *calls, "target_helper", "owner", "important_reader"])}, {})
    repo = str(tmp_path / "r")
    d = diff("a.ts", *(f"{w}()" for w in words), "target_helper()")
    assert usages.callees(d)[-1] == "target_helper"  # in call order, as before
    assert "target_helper: lib.ts:40" in usages.note(repo, head, d)[0]
    d = diff("a.ts", *(f"{c}()" for c in calls), "x = y.owner")
    text = usages.note(repo, head, d, None, ["important_reader"])[0]
    assert "important_reader: lib.ts:42" in text and "owner: lib.ts:41" not in text


# ------------------------------------------------------------- the display (rule 4)

def common(**terms):
    hits = {n: [(f"src/f{i % 3}.py", i + 1, n) for i in range(300)] for n in terms}
    return usages.Usages(names=list(terms), hits=hits, terms=terms)


def test_added_plain_words_collapse_but_specific_identifiers_keep_locators():
    d = diff("src/a.ts", "x = y.host", "x = y.session_id", "x = y.Before", "x = env.AGENT_BUS_BIN", "x = env.HOME")
    terms = {t.pattern: t for t in usages.terms(d)}
    assert terms["host"].sharp  # new to the diff, which kept its long line before
    lines = usages.render(common(**terms), within={"src/a.ts"}).splitlines()
    for n in ("session_id", "AGENT_BUS_BIN", "HOME"):
        assert any(l.startswith(f"{n} (") and "too common to list; most in" in l for l in lines)
    assert not any(l.startswith(("host", "Before")) for l in lines)
    shared = next(l for l in lines if l.startswith("Over 100 hits each, none in the changed files: "))
    assert "host (300 hits" in shared and "Before (300 hits" in shared


# ------------------------------------------------------------- a changed definition's callers (rule 5)

def test_common_changed_definitions_show_qualified_or_call_form_hits(tmp_path):
    prose = "".join("# a note here\n" for _ in range(150))
    old = {"src/usages.py": "def note():\n    return 1\n", "src/words.py": prose,
           "src/worker.py": "import usages\n\n\ndef review():\n    return usages.note()\n",
           "cmd/main.go": "package main\n\nfunc connect() {\n\tx := 1\n}\n\nfunc run() {\n\tconnect()\n}\n",
           "app/a.ts": "connect(1);\n",  # another function: after the calls beside the definition
           "docs/words.go": "package docs\n\n" + "// connect here, or connect( there\n" * 150}
    path, head, d = change(tmp_path, old, {"src/usages.py": "def note():\n    return 2\n",
                                           "cmd/main.go": old["cmd/main.go"].replace("x := 1", "x := 2")})
    text = usages.note(path, head, d, within={"src/usages.py", "cmd/main.go"})[0]
    note = next(l for l in text.splitlines() if l.startswith("note ("))
    assert ("too common to list; written usages.note: 1 hit in 1 file at src/worker.py:5 (in review 4-5); "
            "of all, most in src/words.py (150)") in note
    connect = next(l for l in text.splitlines() if l.startswith("connect ("))
    assert "too common to list; written connect(): 2 hits in 2 files at cmd/main.go:8; app/a.ts:1; of all, most in" in connect


def test_a_common_definition_nothing_calls_keeps_its_line(tmp_path, monkeypatch):
    path, head, d = change(tmp_path, {"src/a.py": "def note():\n    return 1\n", "src/w.py": "# a note here\n" * 150},
                           {"src/a.py": "def note():\n    return 2\n"})
    line = next(l for l in usages.note(path, head, d)[0].splitlines() if l.startswith("note ("))
    assert "too common to list; most in src/w.py (150)" in line and "written" not in line
    # Nor does a search that failed, or had no time, take it away.
    head = commit(Path(path), {"src/b.py": "import a\na.note()\n"})
    assert "written a.note: 1 hit" in usages.note(path, head, d)[0]
    u = usages.search(path, head, ["note"])
    monkeypatch.setattr(usages, "_run_grep", lambda *a, **k: None)
    usages.narrow(path, head, u, d)
    assert not u.near and "most in src/w.py" in usages.render(u)


def near(tmp_path, before, after, name="note"):
    repo, head, d = change(tmp_path, {"src/w.py": "# a note here\n" * 150, **before}, after)
    text = usages.note(repo, head, d)[0]
    return next(l for l in text.splitlines() if l.startswith(f"{name} (")).split("; of all")[0]


def test_the_module_is_the_one_whose_definition_changes(tmp_path):  # codex-7
    f = "def note():\n    return 1\n\n\ndef other():\n    return 1\n"
    before = {"src/a.py": f, "src/z.py": f, "src/use.py": "import a, z\na.note()\nz.note()\n"}
    line = near(tmp_path, before, {"src/a.py": f.replace("other():\n    return 1", "other():\n    return 2"),
                                   "src/z.py": f.replace("note():\n    return 1", "note():\n    return 2")})
    assert line.endswith("written z.note: 1 hit in 1 file at src/use.py:3")
    line = near(tmp_path / "both", before, {p: f.replace("return 1", "return 2") for p in ("src/a.py", "src/z.py")})
    assert line.endswith("written a.note or z.note: 2 hits in 1 file at src/use.py:2,3")


@pytest.mark.parametrize("other", ["def g(cfg):\n    return cfg.note, cfg['note']\n", "class M:\n    note: str\n"])
def test_a_file_that_only_reads_the_name_or_has_a_field_of_it_is_no_home(tmp_path, other):  # antigravity-1
    line = near(tmp_path, {"src/a_job.py": "def note():\n    return 1\n", "src/z_other.py": "x = 1\n",
                           "src/use.py": "from a_job import note\nz_other.note\nnote()\n"},
                {"src/a_job.py": "def note():\n    return 2\n", "src/z_other.py": other})
    assert line.endswith("written note(): 1 hit in 1 file at src/use.py:3")


def test_a_changed_test_helper_doesnt_order_the_calls(tmp_path):  # antigravity-1
    go, ts = "package main\n\nfunc note() {\n\tx(%d)\n}\n", "function note() {\n  x(%d)\n}\n"
    line = near(tmp_path, {"cmd/main.go": go % 1, "tests/app.ts": ts % 1, "app/a.ts": "note()\n",
                           "pkg/other.go": "package pkg\n\nvar a = note()\n"},
                {"cmd/main.go": go % 2, "tests/app.ts": ts % 2})
    assert "at pkg/other.go:3; app/a.ts:1" in line


def test_a_qualified_mention_is_looked_up_with_the_identifiers(tmp_path):  # antigravity-2
    defs = "".join(f"function {n}() {{}}\n" for n in [*(f"call_{i}" for i in range(19)), "owner"])
    _, head, _ = change(tmp_path, {"lib.ts": defs, "snapshot.ts": "function ensure() {}\nsnapshot.ensure()\n"}, {})
    d = diff("a.ts", *(f"call_{i}()" for i in range(19)), "x = y.owner")
    assert "ensure: snapshot.ts:1" in usages.note(str(tmp_path / "r"), head, d, None, ["snapshot.ensure"])[0]


@pytest.mark.parametrize("use, lead", [
    ("pkg.usages.note()", "usages.note"),  # codex-10
    ('text = f"{usages.note()}"', "usages.note"),  # codex-11
    ('text = f"n: {note()}"', "note()"),
])
def test_a_full_path_and_an_interpolated_call_are_uses(tmp_path, use, lead):
    line = near(tmp_path, {"pkg/usages.py": "def note():\n    return 1\n",
                           "src/b.py": "x = '{usages.note()}'\ny = f\"{{note()}} {d['usages.note']}\"\n", "src/c.py": use + "\n"},
                {"pkg/usages.py": "def note():\n    return 2\n"})
    assert line.endswith(f"written {lead}: 1 hit in 1 file at src/c.py:1")


@pytest.mark.parametrize("path, line, runs", [
    ("a.py", "f\"{u.note({'x': 1})}\"", True),  # codex-11: nested braces
    ("a.py", "f\"{name}\" + \"{u.note()}\"", False),  # codex-12: each string by its own kind
    ("a.py", "\"{u.note()}\" + f'{name}'", False),
    ("a.py", "rf'''{x!r:>{w}} {u.note()}'''", True),
    ("a.py", 'f"{d["k"]} {u.note()}"', True),  # Python 3.12's nested quotes
    ("a.py", "f\"{{u.note()}} {'u.note()'}\"", False),
    ("a.py", "f\"{f'{u.note()}'}\"", True),
    ("a.py", 'x = 1  # f"{u.note()}"', False),
    ("a.ts", "`a ${u.note({ b: '}' })}`", True),
    ("a.ts", "'${u.note()}'", False),
    ("a.ts", "`\\${u.note()}`", False),
    ("a.go", '"${u.note()}"', False),
    ("a.nix", '"${u.note()}"', True),
    ("a.rb", '"#{u.note()}"', True),
    ("a.rb", "'#{u.note()}'", False),
])
def test_only_a_string_that_runs_code_has_code(path, line, runs):
    assert ("u.note()" in usages._runs(line, path) or "u.note({" in usages._runs(line, path)) is runs


def test_a_comment_or_string_that_names_it_is_no_caller(tmp_path):  # codex-8
    line = near(tmp_path, {"src/usages.py": "def note():\n    return 1\n",
                           "src/b.py": "x = 1  # usages.note is documented here\ny = 'usages.note'\n",
                           "src/c.py": "from usages import note\nnote()\n"},
                {"src/usages.py": "def note():\n    return 2\n"})
    assert line.endswith("written note(): 1 hit in 1 file at src/c.py:2")


# ------------------------------------------------------------- discussions (rule 6)

def test_discussion_common_helpers_keep_definition_locators(tmp_path):
    path, head, _ = change(tmp_path, {}, {
        "src/bus.py": "def watch():\n    return 1\n\n\ndef post():\n    return 2\n",
        "src/w.py": "# watch and post\n" * 150})
    text = usages.note(path, head, "", None, usages.mentioned(["Should `watch` and `post` change?"]),
                       mentioned_as="", define=True)[0]
    for n, where in (("watch", "src/bus.py:1-2"), ("post", "src/bus.py:5-6")):
        assert f"{n} (151 hits in 2 files): too common to list; most in src/w.py (150)" in text
        assert where in text
