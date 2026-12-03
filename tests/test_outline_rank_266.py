"""#266: the other long files' outlines put the files the thread names first, and a file that is
mostly module-level constants (``prompts.py``) has them in its outline."""
from agent_bus import usages
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_other_outlines import CALLS, _files, _other
from test_outline_once import _sh
from test_prompt_polish_2 import _long
from test_review_rounds import calls, git_repo
from test_usage_defs import change


def test_named_files_are_the_python_file_names_in_the_texts():
    texts = ["See `src/agent_bus/service.py` and worker.py:120; not a.py.bak's or x/README.md.",
             None, "./tests/test_x.py, then service.py again (and the stub `types.pyi`)."]
    assert usages.named_files(texts) == ["src/agent_bus/service.py", "worker.py", "./tests/test_x.py", "service.py",
                                         "types.pyi"]


def test_files_the_thread_names_come_first_and_one_named_by_path_is_outlined_unused(tmp_path, monkeypatch):
    uses = "from app import launch_app\n\n\ndef caller():\n    return launch_app(1)\n\n\n"
    repo, head, diff = _files(tmp_path, **{"tests/test_big.py": uses + _long("t_helper"),
                                           "src/user.py": uses + _long("u_helper")})
    order = lambda text: [x.split(":")[0].strip() for x in _other(text) if x.startswith("  ")]  # noqa: E731
    assert order(usages.note(repo, head, diff)[0]) == ["src/lib.py", "src/user.py", "tests/test_big.py"]
    # Named by file name or path: first, in the order of the other rules (a test file last).
    text = usages.note(repo, head, diff, files=["test_big.py", "user.py"])[0]
    assert order(text) == ["src/user.py", "tests/test_big.py", "src/lib.py"]
    # far.py neither defines nor uses a name: outlined only when named by its path.
    assert "far.py" not in usages.note(repo, head, diff, files=["far.py"])[0]
    text = usages.note(repo, head, diff, files=["src/far.py", "src/app.py", "src/gone.py"])[0]
    assert order(text) == ["src/far.py", "src/lib.py", "src/user.py", "tests/test_big.py"]
    # codex-3: a path named exactly comes before a file whose path only ends with a name, and
    # ``./`` makes a root-level name a path.
    text = usages.note(repo, head, diff, files=["lib.py", "src/user.py"])[0]
    assert order(text)[:2] == ["src/user.py", "src/lib.py"]
    # A smaller budget keeps the named file whole and cuts the others first.
    monkeypatch.setattr(usages, "OTHER_OUTLINE_CHARS", 3_000)
    lines = _other(usages.note(repo, head, diff, files=["src/user.py"])[0])
    assert lines[0].startswith("  src/user.py: caller 4-5;") and "more definitions" not in lines[0]


def test_a_file_mostly_of_constants_has_them_in_its_outline():
    consts = "".join(f'NOTE_{i} = """\n{"x" * 400}\n"""\n\n' for i in range(100))
    text = f"import os\n\n{consts}\ndef render(x):\n    return x\n\n\n_PRIVATE: str = '''\na\n'''\nn = 1\n"
    outline = usages.py_scopes(text).outline
    assert outline[0] == ("NOTE_0", 3, 5, ()) and outline[1] == ("NOTE_1", 7, 9, ())
    assert [d[0] for d in outline[-2:]] == ["render", "_PRIVATE"] and "n" not in [d[0] for d in outline]
    # A file mostly of functions keeps an outline of only its definitions.
    assert all(not d[0].startswith(("NOTE", "_PRIVATE")) for d in usages.py_scopes(text + _long("f", 300)).outline)


def test_a_review_ranks_the_files_its_evidence_names(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    git_repo(repo)
    small = "from lib import helper\n\n\ndef launch_app(x):\n    return x\n"
    uses = "from app import launch_app\n\n\ndef caller():\n    return launch_app(1)\n\n\n"
    (repo / "src").mkdir()
    for path, text in {"src/app.py": small, "src/lib.py": _long("helper"), "src/user.py": uses + _long("u_helper"),
                       "src/far.py": _long("unrelated")}.items():
        (repo / path).write_text(text)
    _sh(repo, "git", "add", "-A")
    _sh(repo, "git", "commit", "-qm", "base")
    base = _sh(repo, "git", "rev-parse", "HEAD")
    (repo / "src/app.py").write_text(CALLS)
    _sh(repo, "git", "commit", "-qam", "calls helper")
    head = _sh(repo, "git", "rev-parse", "HEAD")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("antigravity", str(repo), base, head,
                                evidence=[{"title": "Context", "text": "The caller is in src/far.py."}])["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    prompt = calls(env)[-1]["prompt"]
    assert [x.split(":")[0].strip() for x in _other(prompt) if x.startswith("  ")] == [
        "src/far.py", "src/lib.py", "src/user.py"]
    # codex-4: a follow-up keeps the files the thread named before it, whatever its prompt.
    (repo / "src/app.py").write_text(CALLS.replace("helper(x)", "helper(x + 1)"))
    _sh(repo, "git", "commit", "-qam", "again")
    again = _sh(repo, "git", "rev-parse", "HEAD")
    claude.request_review("antigravity", str(repo), base, again, prev_head_commit_id=head)
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    w.run()
    assert w.named_files == ["src/far.py"]


def test_a_file_named_by_path_is_outlined_when_nothing_else_is_shown(tmp_path):
    """codex-1: a change to a README only, with a long file named by its path (``./`` too)."""
    before = {"README.md": "old\n", "src/far.py": _long("unrelated"), "top.py": _long("top")}
    repo, head, diff = change(tmp_path, before, {**before, "README.md": "new\n"})
    assert usages.note(repo, head, diff) == ("", False, False)
    assert usages.note(repo, head, diff, files=["far.py"]) == ("", False, False)
    text, _, _ = usages.note(repo, head, diff, files=["src/far.py", "./top.py"])
    assert [x.split(":")[0].strip() for x in _other(text) if x.startswith("  ")] == ["src/far.py", "top.py"]
    # antigravity-1: a root-level file named by its file name ranks as named; ``./top.py`` names
    # only the root one.
    assert usages._rank("top.py", ["top.py"]) == 1 and usages._rank("sub/top.py", ["top.py"]) == 1
    assert usages._rank("top.py", ["./top.py"]) == 0 and usages._rank("sub/top.py", ["./top.py"]) == 2
    # A path to no long file shows nothing.
    assert usages.note(repo, head, diff, files=["src/gone.py"]) == ("", False, False)


def test_an_outline_record_from_another_outline_form_is_no_baseline(env, no_spawn):
    """codex-2: an older build's record (no "format") was of outlines without constants."""
    import json
    bus, repo = env["bus"], env["repo"]
    git_repo(repo)
    base = _sh(repo, "git", "rev-parse", "HEAD")
    (repo / "a.txt").write_text("next\n")
    _sh(repo, "git", "commit", "-qam", "e")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("antigravity", str(repo), base, _sh(repo, "git", "rev-parse", "HEAD"))["thread"]["id"]
    w = Worker(bus, bus.jobs(tid)[-1]["id"])
    bus.set_peer_session(tid, "antigravity", "s1")
    rec = {"session": "s1", "heads": {"h" * 40: ["big.py"]}}
    w.event("outline", json.dumps(rec), "antigravity")
    assert w.outlined_baseline("antigravity") == {}
    w.event("outline", json.dumps({**rec, "format": usages.OUTLINE_FORMAT}), "antigravity")
    assert w.outlined_baseline("antigravity") == {"big.py": "h" * 40}
