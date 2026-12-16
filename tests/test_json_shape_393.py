"""#393 (settled with codex in t-e0a251, P3): a review prompt carries, after the diff, a
structural summary of each large changed JSON file, computed from the head's copy: repeated
identifiers among one array's elements with their lines, where the diff's added lines sit, and
the shape two levels deep.  Only strict JSON; capped; never for a reviewer on another machine."""
import json
import os
import subprocess
import time

import pytest

from agent_bus import jsonshape
from agent_bus.service import Service
from test_review_rounds import calls, git_repo, run_job
from test_reviewer_friction import verdict


def dashboard(dup=True, rows=40):
    panels = [{"id": i, "title": f"P{i}", "gridPos": {"h": 8, "w": 12},
               "targets": [{"refId": "A", "expr": f"up{{i=\"{i}\"}}"}, {"refId": "B", "expr": "x"}]}
              for i in range(1, rows + 1)]
    if dup:
        panels[30]["id"] = panels[5]["id"]
    return {"uid": "dash", "title": "D", "panels": panels, "templating": {"list": [{"name": "job"}]}}


def text_of(doc):
    return json.dumps(doc, indent=2) + "\n"


def line_of(text, needle, nth=0):
    lines = text.split("\n")
    hits = [i + 1 for i, l in enumerate(lines) if needle in l]
    return hits[nth]


def test_a_repeated_id_names_both_elements_and_their_lines():
    text = text_of(dashboard())
    out = jsonshape.summarize(text, [])
    start6 = line_of(text, '"id": 6,') - 1  # the element's "{" is the line before its first member
    start31 = line_of(text, '"id": 6,', 1) - 1
    assert out[0] == f'repeated in /panels: "id" 6 at /panels/5 (line {start6}), /panels/30 (line {start31})'
    # refId "A" is in every panel's targets, but never twice in one array: no row for it.
    assert not any("refId" in l for l in out if l.startswith("repeated"))
    assert [l for l in out if l.startswith("repeated")] == [out[0]]


def test_repeats_keep_types_apart_and_skip_empty_and_boolean_values():
    doc = {"a": [{"id": 1}, {"id": "1"}, {"uid": ""}, {"uid": ""}, {"id": True}, {"id": True},
                 {"refId": "B"}, {"refId": "B"}, {"refId": "B"}, {"refId": "B"}, {"refId": "B"}, {"name": "x"},
                 {"name": "x"}]}
    rows = [l for l in jsonshape.summarize(json.dumps(doc), []) if l.startswith("repeated")]
    assert rows == ['repeated in /a: "refId" "B" at /a/6 (line 1), /a/7 (line 1), /a/8 (line 1), /a/9 (line 1), '
                    'and 1 more']


def test_a_changed_range_is_placed_in_the_innermost_element_two_arrays_deep():
    text = text_of(dashboard(dup=False))
    expr = line_of(text, 'up{i=\\"3\\"}')
    out = jsonshape.summarize(text, [expr])
    first = line_of(text, '"id": 3,') - 1
    assert f"changed line {expr}: in /panels/2/targets/0 (lines {expr - 2}-{expr + 1}, refId \"A\")" in out
    # A range across two sibling panels: the array holding both isn't an element, so the range alone.
    end = line_of(text, '"id": 4,')
    out = jsonshape.summarize(text, list(range(first + 2, end + 1)))
    assert f"changed lines {first + 2}-{end}" in out
    # A panel's own line: the panel, with its id.
    out = jsonshape.summarize(text, [first + 1])
    assert any(l.startswith(f"changed line {first + 1}: in /panels/2 (lines {first}-") and l.endswith(", id 3)")
               for l in out)


def test_only_three_ranges_and_the_shape_two_levels_deep():
    text = text_of(dashboard(dup=False))
    out = jsonshape.summarize(text, [3, 10, 20, 30, 40])
    assert sum(l.startswith("changed") for l in out) == 3
    assert "[2 more changed ranges: see the diff]" in out
    shape = [l for l in out if l.startswith("shape")]
    assert shape == [
        'shape (root): object; members: "uid" string, "title" string, "panels" array(40), "templating" object',
        'shape /panels: array(40) of object; members: "id" number, "title" string, "gridPos" object, '
        '"targets" array(2)',
        'shape /templating: object; members: "list" array(1)',
    ]
    nested = jsonshape.shape({"a": [{"b": 1}, {"c": None}], "d": [[1], [2, 3]]})
    assert nested == ['(root): object; members: "a" array(2), "d" array(2)',
                      '/a: array(2) of object; members: "b"? number, "c"? null',
                      '/d: array(2) of array(1-2)']


@pytest.mark.parametrize("bad, why", [
    ('{"a": 1, "a": 2}', 'a duplicate object member "a"'),
    ('{"a": NaN}', "a non-finite number (NaN)"),
    ('{"a": 1,}', "not strict JSON (Illegal trailing comma"),
    ('// c\n{}', "not strict JSON (Expecting value at line 1 column 1)"),
    ('{"a": 1} {}', "not strict JSON (Extra data"),
])
def test_anything_but_strict_json_gets_a_reason_and_no_summary(bad, why):
    with pytest.raises(jsonshape.Skip) as e:
        jsonshape.summarize(bad, [1])
    assert str(e.value).startswith(why)


def test_without_offsets_the_summary_drops_only_the_line_numbers(monkeypatch):
    def broken(context):
        def scan(s, i):
            raise RecursionError
        return scan
    monkeypatch.setattr(jsonshape.json.scanner, "py_make_scanner", broken)
    out = jsonshape.summarize(text_of(dashboard()), [5])
    assert out[0] == 'repeated in /panels: "id" 6 at /panels/5, /panels/30'
    assert out[1] == "changed line 5"
    with pytest.raises(jsonshape.Skip, match="nested too deep"):
        jsonshape.summarize("[" * 200_000 + "]" * 200_000, [])


def block(copy, files):
    return jsonshape.block(str(copy), files, 150, 24_000)


def test_the_block_picks_large_json_files_and_caps_them(tmp_path):
    big = text_of(dashboard())
    (tmp_path / "a.json").write_text(big)
    (tmp_path / "small.json").write_text('{"a": 1}\n')
    (tmp_path / "long.json").write_text("[\n" + "1,\n" * 160 + "1\n]\n")
    # 151 lines with no newline at the end: over 150 lines too (codex-6 of t-8c97d8).
    (tmp_path / "unended.json").write_text("[\n" + "1,\n" * 149 + "1]")
    (tmp_path / "bad.json").write_text("{" + " " * 30_000 + "\n")
    (tmp_path / "b.yaml").write_text(big)
    os.symlink(tmp_path / "a.json", tmp_path / "link.json")
    names = ["a.json", "small.json", "long.json", "unended.json", "bad.json", "b.yaml", "link.json", "gone.json"]
    out = block(tmp_path, [(n, []) for n in names])
    lines = out.split("\n")
    assert lines[0] == f"a.json ({big.count(chr(10)):,} lines, {len(big):,} bytes):"
    assert lines[1].startswith('  repeated in /panels: "id" 6 at /panels/5 (line ')
    assert "long.json (163 lines, " in out and "  shape (root): array(161) of number" in out
    assert "unended.json (151 lines, " in out
    assert lines[-1].startswith("bad.json: not summarized: not strict JSON (Expecting property name")
    assert "small.json" not in out and "b.yaml" not in out and "link.json" not in out
    assert block(tmp_path, []) == ""


def test_caps_are_bytes_with_room_for_their_notices(tmp_path):
    """codex-2, codex-6 and codex-7 of t-8c97d8: whole lines within FILE_BYTES of UTF-8 a file and
    BLOCK_BYTES a block, the notices included; at most MAX_FILES files; cut in one pass."""
    wide = {"panels": [{"id": f"\U0001F600{i // 2}"} for i in range(60)]}  # 30 repeat rows, 4-byte emoji
    (tmp_path / "w.json").write_text(json.dumps(wide) + "\n" * 200)
    out = block(tmp_path, [("w.json", [])] * 6)
    assert len(out.encode()) <= jsonshape.BLOCK_BYTES
    parts = out.split("\nw.json (")
    assert all(len(("w.json (" + p).encode()) <= jsonshape.FILE_BYTES for p in parts[1:])
    assert out.count(" more lines of this summary not shown]") == 4
    assert out.endswith("[2 more changed JSON files not checked: at most 4 summarized a prompt]")
    many = {"a": [{"id": i % 20_000} for i in range(40_000)]}  # 20,000 repeats, a few kept
    (tmp_path / "many.json").write_text(json.dumps(many))
    out = block(tmp_path, [("many.json", [])])
    assert "[" + str(20_000 - jsonshape.MAX_ROWS) + " more repeated values not listed]" not in out  # cut before it
    assert out.endswith(" more lines of this summary not shown]") and len(out.encode()) <= jsonshape.FILE_BYTES
    (tmp_path / "huge.json").write_text("[" + "1," * (jsonshape.READ_MAX // 2) + "1]")
    assert block(tmp_path, [("huge.json", [])]).startswith("huge.json: not summarized: over 1 MiB")


def test_the_read_budget_counts_the_files_read_to_size_them(tmp_path, monkeypatch):
    monkeypatch.setattr(jsonshape, "PROMPT_READ_MAX", 50_000)
    for i in range(5):
        (tmp_path / f"s{i}.json").write_text("[" + "1," * 10_000 + "1]")  # 20 KB, one line: small
    (tmp_path / "a.json").write_text(text_of(dashboard()))
    out = block(tmp_path, [(f"s{i}.json", []) for i in range(5)] + [("a.json", [])])
    assert out == ""  # two small files' reads leave too little for the third: nothing summarized
    out = block(tmp_path, [("a.json", [])] + [(f"s{i}.json", []) for i in range(5)])
    assert out.startswith("a.json (") and out.endswith(
        "[4 more changed JSON files not checked: this prompt's 0 MiB read limit is used]")


def test_hostile_inputs_get_a_reason_or_a_bounded_summary(tmp_path):
    # codex-3: an integer past Python's digit limit is a reason, and the next file is still summarized.
    (tmp_path / "num.json").write_text('{"a": ' + "9" * 5000 + "}" + " " * 30_000)
    (tmp_path / "a.json").write_text(text_of(dashboard()))
    out = block(tmp_path, [("num.json", []), ("a.json", [])])
    assert out.startswith("num.json: not summarized: a number too long to convert\na.json (")
    # codex-4: a lone surrogate from an escape comes out escaped, so the block encodes.
    (tmp_path / "sur.json").write_text('{"\\ud800": [{"id": "\\udc00"}, {"id": "\\udc00"}]}' + " " * 30_000)
    out = block(tmp_path, [("sur.json", [])])
    out.encode("utf-8")
    assert '"id" "\\udc00" at /\\ud800/0 (line 1), /\\ud800/1 (line 1)' in out
    (tmp_path / "dup.json").write_text('{"\\ud800": 1, "\\ud800": 2}' + " " * 30_000)
    assert block(tmp_path, [("dup.json", [])]).encode("utf-8")
    # codex-1: a long key over a long array: pointers are spelled out only for what is shown, cut.
    key = "k" * 100_000
    (tmp_path / "long.json").write_text(json.dumps({key: [{"id": 1}] * 2 + [0] * 100_000}))
    out = block(tmp_path, [("long.json", [1])])
    assert f'repeated in /{"k" * 40}...: "id" 1 at /{"k" * 40}.../0 (line 1), /{"k" * 40}.../1 (line 1)' in out
    assert len(out.encode()) <= jsonshape.FILE_BYTES


def test_a_line_siblings_share_is_not_given_to_one_of_them():
    """codex-5 of t-8c97d8: on a minified line, the changed range is placed only where no sibling
    shares a line of it."""
    text = '[\n{"id": 1}, {"id": 2},\n{"id": 3}\n]\n'
    assert "changed line 2" in jsonshape.summarize(text, [2])
    assert 'changed line 3: in /2 (lines 3-3, id 3)' in jsonshape.summarize(text, [3])
    nested = '{"a": [{"b": [1, 2], "id": 7}]}'
    assert jsonshape.summarize(nested, [1])[0] == "changed line 1: in /a/0 (lines 1-1, id 7)"
    # A sibling of an ancestor shares the line: no element at all (codex-5, again).
    assert jsonshape.summarize('[{"id":1,"x":[42]},{"id":2}]', [1])[0] == "changed line 1"
    two = '[\n{"id": 1, "x": [42]},\n{"id": 2, "x": [7, {"a": 1}]}\n]\n'
    assert jsonshape.summarize(two, [3])[0] == "changed line 3: in /1 (lines 3-3, id 2)"


def test_many_small_json_files_are_one_pass(tmp_path):
    """codex-8 of t-8c97d8: no rescan of the rest of the list per file (quadratic, it took
    seconds at this size)."""
    (tmp_path / "s.json").write_text("{}\n")
    start = time.monotonic()
    assert block(tmp_path, [("s.json", [])] * 20_000 + [("x.txt", [])] * 20_000) == ""
    assert time.monotonic() - start < 10


def test_the_same_file_and_diff_give_the_same_text(tmp_path):
    (tmp_path / "a.json").write_text(text_of(dashboard()))
    runs = {block(tmp_path, [("a.json", [12, 13, 40])]) for _ in range(3)}
    assert len(runs) == 1


def commit(repo, files):
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=genv)
    subprocess.run(["git", "commit", "-qm", "c"], cwd=repo, check=True, env=genv)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def test_first_pass_and_follow_up_prompts_carry_it_after_the_diff(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, _ = git_repo(repo)
    doc = dashboard(dup=False)
    h1 = commit(repo, {"dash/d.json": text_of(doc), "small.json": "{}\n"})
    claude = Service(bus, "claude", bus.register_session("claude"))
    monkeypatch.setenv("FAKE_REPLY_CODEX", verdict("approve"))
    tid = claude.request_review("codex", str(repo), base, h1,
                                evidence=[{"title": "Change description", "text": "why"}])["thread"]["id"]
    run_job(bus, tid)
    first = calls(env)[0]["prompt"]
    diff, shape, evidence, fmt = (first.index("\n=== DIFF ===\n"), first.index("\n=== JSON STRUCTURE ===\n"),
                                  first.index("\n=== EVIDENCE 1 of 1 ===\n"), first.index("\n=== VERDICT FORMAT ===\n"))
    assert diff < shape < evidence < fmt
    assert "Structure of the large JSON files the change touches" in first
    assert "\ndash/d.json (" in first and '  shape /panels: array(40) of object' in first
    assert "small.json (" not in first[shape:]
    # A new file's added lines are its whole text: the first range is the file's, so no element.
    assert "\n  changed lines 1-" in first
    # The follow-up: the interdiff's file, with the planted repeat and the changed panel.
    doc["panels"][30]["id"] = 6
    h2 = commit(repo, {"dash/d.json": text_of(doc)})
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    run_job(bus, tid)
    follow = calls(env)[-1]["prompt"]
    assert "Interdiff since the head you last reviewed" in follow
    # Unsealed (no section markers in a follow-up), after the diff, ahead of the verdict's tail.
    at = follow.index("\nStructure of the large JSON files the interdiff touches")
    assert follow.index("```diff") < at and "=== JSON STRUCTURE ===" not in follow and "<section " not in follow
    assert '\n  repeated in /panels: "id" 6 at /panels/5 (line ' in follow
    assert "\n  changed line " in follow and ": in /panels/30 (lines " in follow
