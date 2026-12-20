"""#433: READING NOTES missed a hyphenated backticked name and the name of a deleted file, so a
reviewer that can't search read 40 of 110 files to look for what still named them."""
from agent_bus import usages

from test_usage_defs import change, sh

# fantashley/dotfiles#248 (t-a37564), cut down: a host's file deleted, one reference left behind.
BEFORE = {"flake.nix": '{\n  outputs = { self }: {\n    hosts = [ ./machines/macbook-work.nix ./machines/nuc.nix ];\n  };\n}\n',
          "machines/macbook-work.nix": "{ pkgs, ... }:\n{\n  home.username = \"work\";\n}\n",
          "machines/nuc.nix": "{ pkgs, ... }:\n{\n  home.username = \"nuc\";\n}\n",
          "docs/hosts.md": "The hosts are nuc and macbook-work.\nNot macbook-work-old.\n"}
AFTER = {**BEFORE, "machines/macbook-work.nix": None,
         "flake.nix": BEFORE["flake.nix"].replace("./machines/macbook-work.nix ", "")}


def test_a_backticked_name_keeps_its_hyphens():
    assert usages.mentioned(["flag leftover references to `macbook-work` and `nixpkgs-zed`"]) == [
        "macbook-work", "nixpkgs-zed"]
    # A dotted one's parts may have them too; a file name is still left out, and so is a flag.
    assert usages.mentioned(["`inputs.nixpkgs-zed`, `macbook-work.nix`, `--no-renames`, `a-`, `-a`"]) == [
        "nixpkgs-zed"]
    # Plain names are found as before.
    assert usages.mentioned(["`base_commit_id` and `TurnResult.launched` and `make()`"]) == [
        "base_commit_id", "launched", "make"]


def test_a_mentioned_hyphenated_name_is_searched_as_a_whole_name(tmp_path):
    repo, head, diff = change(tmp_path, BEFORE, {**BEFORE, "machines/nuc.nix": BEFORE["machines/nuc.nix"] + "# x\n"})
    text, _, _ = usages.note(repo, head, diff, mention=usages.mentioned(["leftover `macbook-work`?"]))
    assert "macbook-work (named in the thread's findings or notes; 2 hits in 2 files):" in text
    assert "docs/hosts.md:1: The hosts are nuc and macbook-work." in text
    assert "macbook-work-old" not in text


def test_a_deleted_files_name_is_searched_as_a_removed_name(tmp_path):
    repo, head, diff = change(tmp_path, BEFORE, AFTER)
    assert usages.removed_files(diff) == [("macbook-work", False)]
    found = {t.pattern: t.kind for t in usages.terms(diff)}
    assert found["macbook-work"] == "gone_file"
    assert "macbook-work" not in usages.symbols(diff)
    text, _, _ = usages.note(repo, head, diff)
    assert ("macbook-work (the name of a file the change deletes or renames: where it is still used; "
            "1 hit in 1 file):") in text
    assert "docs/hosts.md:1: The hosts are nuc and macbook-work." in text


def test_a_deleted_files_name_with_no_use_left_is_one_line(tmp_path):
    repo, head, diff = change(tmp_path, BEFORE, {**AFTER, "docs/hosts.md": "The host is nuc.\n"})
    text, _, _ = usages.note(repo, head, diff)
    assert "\nmacbook-work (the name of a file the change deletes or renames): no uses left at head\n" in text


def test_a_renamed_files_old_name_is_searched_and_a_moved_files_is_not(tmp_path):
    before = {"lib/old_helper.py": "def one():\n    return 1\n", "lib/steady.py": "X = 1\n",
              "tests/old_checks.py": "def test_x():\n    assert 1\n", "main.py": "import old_helper\n"}
    after = {"lib/old_helper.py": None, "lib/new_helper.py": before["lib/old_helper.py"],
             "lib/steady.py": None, "pkg/steady.py": "X = 1\n",
             "tests/old_checks.py": None, "main.py": before["main.py"]}
    repo, head, _ = change(tmp_path, before, after)
    for flags in (["--no-renames"], ["-M"]):  # as a deletion and an addition, and as a rename
        diff = sh(repo, "git", "diff", *flags, "HEAD~1", "HEAD")
        assert ("rename from lib/old_helper.py" in diff) == (flags == ["-M"])
        # A test file's name last (one named test_* is left out, as any such name is); ``steady`` is still a file's name.
        assert usages.removed_files(diff) == [("old_helper", False), ("old_checks", True)]
        text, _, _ = usages.note(repo, head, diff)
        assert "old_helper (the name of a file the change deletes or renames: where it is still used; 1 hit" in text
        assert "main.py:1: import old_helper" in text


def test_file_names_that_name_nothing_are_left_out(tmp_path):
    before = {p: "x\n" for p in ("a/default.nix", "README.md", "src/__init__.py", ".gitignore", "notes/v1.2.txt",
                                 "abc.py", "os.py", "path.py", "keep.txt")}
    repo, head, diff = change(tmp_path, before, {**dict.fromkeys(before), "keep.txt": "y\n"})
    assert usages.removed_files(diff) == []


def test_the_files_names_are_capped(tmp_path):
    before = {f"hosts/host-number-{i}.nix": f"{i}\n" for i in range(7)} | {"keep.txt": "x\n"}
    repo, head, diff = change(tmp_path, before, {**dict.fromkeys(before), "keep.txt": "y\n"})
    got = [t.pattern for t in usages.terms(diff) if t.kind == "gone_file"]
    assert got == [f"host-number-{i}" for i in range(usages.MAX_GONE_FILES)]


HOSTS = {"hosts/workstation.nix": "{ pkgs, ... }:\n{\n  home.username = \"work\";\n  home.stateVersion = \"25.05\";\n}\n",
         "hosts/empty-host.nix": "", "hosts/logo-mark.bin": None,
         "docs/hosts.md": "Use workstation-backup.\nSee old-workstation too.\nAnd hosts/workstation.nix itself.\n"
                          "empty-host and logo-mark are named here.\n"}


def test_a_deleted_empty_or_binary_files_name_is_searched(tmp_path):
    """codex-1: git writes ``deleted file mode`` and no ``+++ /dev/null`` for an empty or a binary file."""
    repo = tmp_path / "r"
    (repo / "hosts").mkdir(parents=True)
    (repo / "hosts/logo-mark.bin").write_bytes(b"\x00\x01\x02binary\x00")
    before = {p: t for p, t in HOSTS.items() if t is not None}
    after = {"hosts/empty-host.nix": None, "hosts/logo-mark.bin": None, "docs/hosts.md": before["docs/hosts.md"] + "x\n"}
    repo, head, diff = change(tmp_path, before, after)
    assert "+++ /dev/null" not in diff and diff.count("deleted file mode") == 2
    assert "Binary files a/hosts/logo-mark.bin and /dev/null differ" in diff
    assert usages.removed_files(diff) == [("empty-host", False), ("logo-mark", False)]
    text, _, _ = usages.note(repo, head, diff)
    for name in ("empty-host", "logo-mark"):
        assert f"{name} (the name of a file the change deletes or renames: where it is still used; 1 hit" in text
    assert "docs/hosts.md:4: empty-host and logo-mark are named here." in text


def test_a_copied_files_name_is_not_a_removed_one(tmp_path):
    """codex-2: a copy section has two paths too, and its source is still there."""
    before = {p: t for p, t in HOSTS.items() if t is not None}
    repo, head, _ = change(tmp_path, before, {"hosts/spare.nix": before["hosts/workstation.nix"]})
    # The source is unchanged, so no section of its own says its name is kept.
    diff = sh(repo, "git", "diff", "-C", "--find-copies-harder", "HEAD~1", "HEAD")
    assert "diff --git a/hosts/workstation.nix b/hosts/workstation.nix" not in diff
    assert "copy from hosts/workstation.nix\ncopy to hosts/spare.nix" in diff
    assert usages.removed_files(diff) == []
    assert "workstation" not in {t.pattern for t in usages.terms(diff)}
    assert "deletes or renames" not in usages.note(repo, head, diff)[0]


def test_a_removed_files_name_is_a_whole_name_in_every_file(tmp_path):
    """codex-3: ``workstation-backup`` in a Markdown file is no use of a deleted ``workstation.nix``."""
    before = {p: t for p, t in HOSTS.items() if t is not None}
    repo, head, diff = change(tmp_path, before, {"hosts/workstation.nix": None})
    assert usages.removed_files(diff) == [("workstation", False)]
    text, _, _ = usages.note(repo, head, diff)
    assert ("workstation (the name of a file the change deletes or renames: where it is still used; "
            "1 hit in 1 file):") in text
    assert "docs/hosts.md:3: And hosts/workstation.nix itself." in text
    assert "workstation-backup" not in text and "old-workstation" not in text
    # With no whole use left it is said to have none.
    repo, head, diff = change(tmp_path / "2", before, {"hosts/workstation.nix": None,
                                                       "docs/hosts.md": "Use workstation-backup.\n"})
    text, _, _ = usages.note(repo, head, diff)
    assert "\nworkstation (the name of a file the change deletes or renames): no uses left at head\n" in text
    # Any other name's hits are as before: a mentioned ``workstation`` is a word of ``workstation-backup`` in prose.
    u = usages.search(repo, head, ["workstation"])
    assert [h[2] for h in u.hits["workstation"]] == ["Use workstation-backup."]
    assert usages.search(repo, head, ["workstation"], whole={"workstation"}).hits["workstation"] == []
