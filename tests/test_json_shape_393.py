"""#393 (settled with codex in t-e0a251, P3): a review prompt carries, after the diff, a
structural summary of each large changed JSON file, computed from the head's copy: repeated
identifiers among one array's elements with their lines, where the diff's added lines sit, and
the shape two levels deep.  Only strict JSON; capped; never for a reviewer on another machine."""
import json
import os
import subprocess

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


def test_the_block_picks_large_json_files_and_caps_them(tmp_path):
    big = text_of(dashboard())
    (tmp_path / "a.json").write_text(big)
    (tmp_path / "small.json").write_text('{"a": 1}\n')
    (tmp_path / "long.json").write_text("[\n" + "1,\n" * 160 + "1\n]\n")
    (tmp_path / "bad.json").write_text("{" + " " * 30_000 + "\n")
    (tmp_path / "b.yaml").write_text(big)
    os.symlink(tmp_path / "a.json", tmp_path / "link.json")
    files = ["a.json", "small.json", "long.json", "bad.json", "b.yaml", "link.json", "gone.json"]
    assert jsonshape.candidates(str(tmp_path), files, 150, 24_000) == ["a.json", "long.json", "bad.json"]
    out = jsonshape.block(str(tmp_path), [("a.json", []), ("long.json", []), ("bad.json", [])])
    lines = out.split("\n")
    assert lines[0] == f"a.json ({big.count(chr(10)):,} lines, {len(big):,} bytes):"
    assert lines[1].startswith('  repeated in /panels: "id" 6 at /panels/5 (line ')
    assert "long.json (163 lines, " in out and "  shape (root): array(161) of number" in out
    assert lines[-1].startswith("bad.json: not summarized: not strict JSON (Expecting property name")
    # One file's lines are cut whole, with a count; a fifth file isn't read.
    wide = {"panels": [{"id": i // 2} for i in range(60)]}  # 30 repeat rows
    (tmp_path / "w.json").write_text(json.dumps(wide))
    out = jsonshape.block(str(tmp_path), [("w.json", [])] * 5)
    assert out.count(" more lines of this summary not shown]") == 4
    assert out.endswith("[1 more large JSON file not summarized: at most 4 a prompt]")
    assert all(len("w.json (" + p) <= 1024 for p in out.split("\nw.json (")[1:])
    (tmp_path / "huge.json").write_text("[" + "1," * (jsonshape.READ_MAX // 2) + "1]")
    assert jsonshape.block(str(tmp_path), [("huge.json", [])]).startswith("huge.json: not summarized: over 1 MiB")
    assert jsonshape.block(str(tmp_path), []) == ""


def test_the_same_file_and_diff_give_the_same_text(tmp_path):
    (tmp_path / "a.json").write_text(text_of(dashboard()))
    runs = {jsonshape.block(str(tmp_path), [("a.json", [12, 13, 40])]) for _ in range(3)}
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
