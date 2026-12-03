"""#266: a reviewer that can't search gets an outline of the long Python files the diff doesn't
change but that define what it calls or use the names searched, after the changed files'."""
from agent_bus import usages

from test_prompt_polish_2 import _long
from test_usage_defs import change

SMALL = "from lib import helper\n\n\ndef launch_app(x):\n    return x\n"
CALLS = "from lib import helper\n\n\ndef launch_app(x):\n    return helper(x)\n"


def _other(text: str) -> list[str]:
    """The other-files outline's lines, its heading left out."""
    assert usages.OTHER_HEADING in text
    return text.split(usages.OTHER_HEADING, 1)[1].split(usages.CLOSE, 1)[0].strip("\n").split("\n")


def _files(tmp_path, after_app=CALLS, **more):
    before = {"src/app.py": SMALL, "src/lib.py": _long("helper"), "src/far.py": _long("unrelated"),
              "src/tiny.py": "def helper_use():\n    return 1\n", **more}
    return change(tmp_path, before, {**before, "src/app.py": after_app})


def test_the_file_a_change_calls_into_gets_an_outline_and_unrelated_or_short_ones_do_not(tmp_path):
    repo, head, diff = _files(tmp_path)
    known = {}
    text, _, outside = usages.note(repo, head, diff, known=known)
    assert not outside and "Outline of the changed files" not in text
    lines = _other(text)
    assert lines[0].startswith("  src/lib.py: helper 4-5; Box 8-16 (open 12-13, shut 15-16); filler_0 19-20; ")
    assert len(lines) == 1 and "far.py" not in text and "tiny.py: " not in text
    # The definition is listed as before; the outline is the whole file's, so it is recorded as given.
    assert "  helper: src/lib.py:4-5" in text and known == {"src/lib.py": head}
    # Outside the copy it is marked, as the other lines are.
    text, _, outside = usages.note(repo, head, diff, readable=frozenset({"src/app.py"}))
    assert outside and "  src/lib.py (not in the copy): helper 4-5;" in text


def test_files_outside_tests_and_definers_come_first_and_the_budget_holds(tmp_path, monkeypatch):
    # A long test file and a long module that call the changed `launch_app`, and lib.py, which
    # defines what it calls.
    uses = "from app import launch_app\n\n\ndef caller():\n    return launch_app(1)\n\n\n"
    repo, head, diff = _files(tmp_path, **{"tests/test_big.py": uses + _long("t_helper"),
                                           "src/user.py": uses + _long("u_helper")})
    text, _, _ = usages.note(repo, head, diff)
    assert [x.split(":")[0] for x in _other(text)] == ["  src/lib.py", "  src/user.py", "  tests/test_big.py"]
    # Their hits still say what they sit in (the files parsed for the outline serve that too).
    assert "src/user.py:5 (in caller 4-5)" in text
    # A smaller budget: the first file cut short with a count, the rest named, all within it.
    monkeypatch.setattr(usages, "OTHER_OUTLINE_CHARS", 600)
    text, _, _ = usages.note(repo, head, diff)
    lines = _other(text)
    assert lines[0].startswith("  src/lib.py: helper 4-5;") and lines[0].endswith(" more definitions]")
    assert lines[-1].startswith("[... no room for the outline of 2 more files")
    assert len(usages.OTHER_HEADING) + 1 + sum(len(x) + 1 for x in lines) <= 600


def test_a_changed_long_file_keeps_its_own_outline_and_a_resumed_session_is_not_given_it_again(tmp_path):
    repo, head, diff = _files(tmp_path)
    # A session given lib.py's outline at this head gets only its name.
    known = {}
    text, _, _ = usages.note(repo, head, diff, seen={"src/lib.py": head}, known=known)
    assert _other(text) == [f"Same as the outline you were given, so not repeated: src/lib.py (at head {head[:12]})"]
    assert known == {"src/lib.py": head}
    # A long file the diff changes is outlined with the changed files only.
    long = _long("helper")
    repo, head, diff = change(tmp_path / "b", {"src/app.py": SMALL, "src/lib.py": long},
                              {"src/app.py": CALLS, "src/lib.py": long.replace("return x\n", "return x + 1\n", 1)})
    text, _, _ = usages.note(repo, head, diff)
    assert "  src/lib.py: helper 4-5" in text.split("Outline of the changed files", 1)[1]
    assert usages.OTHER_HEADING not in text


def test_an_empty_file_is_still_read_and_long_files_are_parsed_once_each_up_to_the_cap(tmp_path, monkeypatch):
    from agent_bus import snapshot
    same = {f"gen/m{i}.py": _long("same") for i in range(20)}
    distinct = {f"src/d{i:02d}.py": _long(f"d{i}") for i in range(20)}
    repo, head, _ = change(tmp_path, {"src/empty.py": "x = 1\n"}, {"src/empty.py": "", **same, **distinct})
    # codex-1: an emptied file is read by default (its old side is rebuilt from it).
    sizes, blobs, _ = usages._read_blobs(repo, snapshot._git_env(repo), head, ["src/empty.py"], usages.MAX_SOURCES)
    assert blobs[sizes["src/empty.py"][0]] == ""
    calls = []
    real = usages.py_scopes
    monkeypatch.setattr(usages, "py_scopes", lambda text: calls.append(1) or real(text))
    # codex-2: twenty paths of one blob are parsed once; distinct ones up to MAX_OTHER_FILES.
    assert len(usages.long_python(repo, head, list(same))) == 20 and len(calls) == 1
    calls.clear()
    found = usages.long_python(repo, head, ["src/empty.py", *distinct])
    assert len(calls) == usages.MAX_OTHER_FILES and [p for _, p in found] == list(distinct)[:usages.MAX_OTHER_FILES]
