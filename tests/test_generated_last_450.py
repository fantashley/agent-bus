"""#450 (settled with codex in t-4c3130): in a reviewer's diff, large changed lockfiles and generated
project files are summarized with every removed line kept, binary files are one list, and all of
them come after the rest."""
import os
import subprocess

import pytest

from agent_bus import config as cfg
from agent_bus import usages
from agent_bus.service import Service
from agent_bus.snapshot import Snapshot
from agent_bus.worker import (DATA_LINES, HEAD_READABLE_LINE, SUMMARY_MARK, Worker, _header_paths, arrange, clipped,
                              is_generated, summarize_data_files, summarize_generated)
from test_review_rounds import calls, git_repo, run_job
from test_reviewer_friction import verdict

CODE = "diff --git a/src/z.py b/src/z.py\n--- a/src/z.py\n+++ b/src/z.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


def snap(*files):
    return Snapshot(head="h" * 40, path="/copy", mode="full", files=sorted(files))


def bumps(n, path="package-lock.json"):
    """``n`` hunks, each a version bump on one line."""
    return (f"diff --git a/{path} b/{path}\nindex 111..222 100644\n--- a/{path}\n+++ b/{path}\n" + "".join(
        f'@@ -{i * 10 + 1},3 +{i * 10 + 1},3 @@\n   "dep{i}": {{\n-    "version": "1.{i}.0"\n+    "version": "2.{i}.0"\n   }}\n'
        for i in range(n)))


def binary(path, kind="M"):
    head = f"diff --git a/{path} b/{path}\n"
    return head + {"M": f"index 1..2 100644\nBinary files a/{path} and b/{path} differ\n",
                   "A": f"new file mode 100644\nindex 0..2\nBinary files /dev/null and b/{path} differ\n",
                   "D": f"deleted file mode 100644\nindex 1..0\nBinary files a/{path} and /dev/null differ\n"}[kind]


def worker():
    w = Worker.__new__(Worker)
    w.config = cfg.Config.load()
    return w


@pytest.mark.parametrize("path", ["Cargo.lock", "a/flake.lock", "web/package-lock.json", "pnpm-lock.yaml", "go.sum",
                                  "ios/App.xcodeproj/project.pbxproj", "x/App.xcscheme", "ios/Package.resolved"])
def test_generated_names(path):
    assert is_generated(path)


def test_names_that_are_not_generated():
    assert not any(is_generated(p) for p in ("src/lock.py", "package.json", "Cargo.toml", "lock", "data/x.json"))


def test_a_large_changed_lockfile_keeps_its_hunk_headers_and_removed_lines():
    diff = bumps(100)
    out = summarize_generated(diff, snap("package-lock.json"))
    lines = out.split("\n")
    assert lines[:4] == diff.split("\n")[:4]
    assert lines[4].startswith(SUMMARY_MARK + "generated file package-lock.json summarized: +100 -100 lines, ")
    assert lines[5:10] == ["@@ -1,3 +1,3 @@", "[=1]", '-    "version": "1.0.0"', "[+2]", "[=3]"]
    assert [l for l in lines[5:-1] if l[0] != "["] == [l for l in diff.split("\n")[4:] if l.startswith(("@@", "-"))]
    assert out.endswith("\n") and len(out) < len(diff)
    pbx = bumps(100, "A.xcodeproj/project.pbxproj")
    assert SUMMARY_MARK in summarize_generated(pbx, snap("A.xcodeproj/project.pbxproj"))


def test_what_is_never_cut():
    lock = "package-lock.json"
    s = snap(lock, "conf.json")
    big = bumps(100)
    small = bumps(DATA_LINES // 2)  # exactly DATA_LINES changed lines
    # A left-out line too long to read in the copy: an added one, or context.
    long_added = big.replace('+    "version": "2.5.0"', "+" + "x" * HEAD_READABLE_LINE)
    long_context = big.replace('   "dep5": {', " " + "x" * HEAD_READABLE_LINE)
    gone = big.replace("index 111", "deleted file mode 100644\nindex 111")
    only_removed = bumps(1).split("@@")[0] + "@@ -1,200 +0,0 @@\n" + "-x\n" * 200
    for d in (small, long_added, long_context, gone, only_removed, bumps(100, "conf.json")):
        assert summarize_generated(d, s) == d
    assert summarize_generated(big, snap()) == big  # not in the copy


def test_a_summary_says_which_entry_changed():
    """codex-1 of t-f92f4b: two changes with the same head and removed lines differ."""
    path = "Cargo.lock"
    def change(at):
        body = "".join(('-v = "1"\n+v = "2"\n' if i == at else ' v = "2"\n') for i in range(3000))
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,3000 +1,3000 @@\n{body}"
    one, two = (summarize_generated(change(at), snap(path)) for at in (10, 20))
    assert one.endswith('[=1-10]\n-v = "1"\n[+11]\n[=12-3000]\n') and "[+21]" in two


def test_blank_context_without_its_space_keeps_the_numbers_right():
    diff = bumps(100) + "@@ -2000,3 +2000,3 @@\n a\n\n-old\n+new\n"
    assert summarize_generated(diff, snap("package-lock.json")).endswith("[=2000]\n[=2001]\n-old\n[+2002]\n")


def test_a_renamed_file_is_named_by_its_rename_lines():
    """codex-5 of t-f92f4b: "a/old b/folder b/new.lock" can be read two ways."""
    diff = bumps(100, "new.lock").replace(
        "diff --git a/new.lock b/new.lock\n",
        "diff --git a/old b/folder b/new.lock\nsimilarity index 50%\nrename from old b/folder\nrename to new.lock\n")
    out = summarize_generated(diff, snap("new.lock", "folder b/new.lock"))
    assert "generated file new.lock summarized" in out and "folder b/new.lock]" not in out


def test_a_collapsed_data_file_comes_after_the_code(env):
    """codex-3 of t-f92f4b."""
    data = ("diff --git a/data/c.json b/data/c.json\n--- a/data/c.json\n+++ b/data/c.json\n@@ -1 +1,200 @@\n-{}\n"
            + "".join(f'+  "key{i}": {i},\n' for i in range(200)))
    w = worker()
    out = w.summarize_data(w.cap_diff(data + CODE), snap("data/c.json", "src/z.py"), interdiff=True)
    assert out.startswith(CODE) and SUMMARY_MARK + "188 more added lines" in out


def test_no_newline_marks_stay_with_removed_lines_only():
    mark = "\\ No newline at end of file\n"
    diff = bumps(100) + f"@@ -2000 +2000 @@\n-old\n{mark}+new\n{mark}"
    assert summarize_generated(diff, snap("package-lock.json")).endswith(f"@@ -2000 +2000 @@\n-old\n{mark}[+2000]\n")


def test_a_new_generated_project_file_is_summarized_as_new_data_is():
    path = "A.xcodeproj/project.pbxproj"
    diff = (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,300 @@\n"
            + "+\tisa = PBXBuildFile;\n" * 300)
    out = summarize_data_files(diff, snap(path))
    assert f"{SUMMARY_MARK}new generated file {path} summarized: 300 lines" in out and out.count("\n+\t") == 12


def test_order_and_the_binary_list():
    lock = bumps(2)
    renamed = ("diff --git a/r.png b/new r.png\nsimilarity index 90%\nrename from r.png\nrename to new r.png\n"
               "index 1..2 100644\nBinary files a/r.png and b/new r.png differ\n")
    mode = ("diff --git a/tool b/tool\nold mode 100644\nnew mode 100755\nindex 1..2\n"
            "Binary files a/tool and b/tool differ\n")
    run = binary("run", "A").replace("100644", "100755")
    quoted = 'diff --git "a/n\\303\\251.png" "b/n\\303\\251.png"\nindex 1..2 100644\n' \
             'Binary files "a/n\\303\\251.png" and "b/n\\303\\251.png" differ\n'
    pure = "diff --git a/p.png b/q.png\nsimilarity index 100%\nrename from p.png\nrename to q.png\n"
    code2 = CODE.replace("z.py", "y.py")
    diff = (binary("a.png", "A") + lock + CODE + binary("d.png", "D") + renamed + mode + run + quoted + pure
            + binary("x b/m.png") + binary("gone.sh", "D").replace("100644", "100755")
            + binary("tool2").replace("100644", "100755") + code2)
    text, listed, sections = arrange(diff)
    # A pure rename has no "Binary files" line, so it stays an entry.
    assert text == CODE + pure + code2 + lock and listed == (
        "[agent-bus: 9 binary files, listed here in place of a diff entry each (A added, M modified, D deleted, "
        "R renamed, C copied; mode 100644 unless given):]\n"
        "A a.png\nD d.png\nR new r.png (from r.png)\nM tool (mode 100644 -> 100755)\nA run (mode 100755)\n"
        "M né.png\nM x b/m.png\nD gone.sh (mode 100755)\nM tool2 (mode 100755)\n")
    assert sections.startswith(binary("a.png", "A") + binary("d.png", "D")) and len(text + sections) == len(diff)
    assert arrange(CODE) == (CODE, "", "") and arrange("") == ("", "", "")


def test_binary_names_that_differ_only_in_escapes_stay_apart():
    """codex-6 of t-f92f4b."""
    quoted = lambda n: f'diff --git "a/{n}" "b/{n}"\nindex 1..2 100644\nBinary files "a/{n}" and "b/{n}" differ\n'  # noqa: E731
    assert arrange(quoted("a\\nb") + quoted("a\\\\nb"))[1].endswith(":]\nM a\\x0ab\nM a\\\\nb\n")


def test_text_that_reads_as_a_binary_or_summary_line_is_neither():
    d = CODE + f"+Binary files a/x and b/x differ\n {SUMMARY_MARK}x\n"
    assert arrange(d + CODE.replace("z.py", "y.py")) == (d + CODE.replace("z.py", "y.py"), "", "")


def test_a_header_path_holding_b_slash():
    assert _header_paths("a/x b/m.png b/x b/m.png") == ("x b/m.png", "x b/m.png")
    assert _header_paths("a/old b/new") == ("old", "new")


def test_code_survives_the_cap_and_the_search_text_keeps_deleted_binaries(env):
    w = worker()
    w.config.max_diff_bytes = 9_000
    d = w.cap_diff(binary("old-logo.png", "D") + bumps(100) + CODE)
    assert "+x = 2" not in d
    out = w.summarize_data(d, snap("package-lock.json", "src/z.py"))
    assert out.startswith(CODE) and "D old-logo.png\n" in out and not clipped(out) and not out.whole
    assert out.raw == d.raw and out.overview == d.overview
    assert out.plain.startswith(CODE) and '+    "version": "2.0.0"' in out.plain  # whole changed lines
    assert ("old-logo", False) in usages.removed_files(out.plain)  # codex-2 of t-f92f4b: whatever the cap
    w.config.max_diff_bytes = 200_000
    assert "deleted file mode" in w.summarize_data(w.cap_diff(d.raw), snap("package-lock.json")).plain


def test_a_diff_only_arranged_is_whole(env):
    w = worker()
    d = w.cap_diff(binary("a.png") + bumps(100) + CODE)
    out = w.arrange_diff(d)  # what a reviewer on another machine gets: nothing summarized
    assert out == CODE + bumps(100) + arrange(binary("a.png"))[1] and out.whole
    assert w.summarize_data(d, Snapshot(head="h" * 40)) == out  # no copy: nothing to point at
    w.config.max_diff_bytes = 100
    assert clipped(w.arrange_diff(d)) and not w.arrange_diff(d).whole


def test_a_first_pass_and_a_follow_up_put_the_code_first(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    git_repo(repo)
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")

    def commit(v):
        (repo / "Cargo.lock").write_text("".join(f'name = "d{i}"\nversion = "{v}.{i}"\n\n' for i in range(200)))
        (repo / "a.png").write_bytes(b"\0" + str(v).encode())
        (repo / "zz.py").write_text(f"x = {v}\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=genv)
        subprocess.run(["git", "commit", "-qm", "c"], cwd=repo, check=True, env=genv)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                              text=True).stdout.strip()

    heads = [commit(v) for v in (1, 2, 3)]
    claude = Service(bus, "claude", bus.register_session("claude"))
    monkeypatch.setenv("FAKE_REPLY_CODEX", verdict("approve"))
    tid = claude.request_review("codex", str(repo), heads[0], heads[1])["thread"]["id"]
    run_job(bus, tid)
    claude.request_review("codex", str(repo), heads[0], heads[2], prev_head_commit_id=heads[1])
    run_job(bus, tid)
    first, second = [c["prompt"] for c in calls(env)][-2:]
    for prompt, old, new in ((first, 1, 2), (second, 2, 3)):
        code, lock, pngs = (prompt.index(x) for x in (f"+x = {new}\n", SUMMARY_MARK, "\nM a.png\n"))
        assert code < lock < pngs
        assert f'-version = "{old}.7"' in prompt and f'+version = "{new}.7"' not in prompt
        assert "Binary files" not in prompt
