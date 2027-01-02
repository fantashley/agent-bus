"""#266: noise in the names searched for a reviewer that can't search, and the Python names a
change edits that weren't searched (class attributes, private constants)."""
from pathlib import Path

from agent_bus import usages
from test_usage_defs import change, kinds

DATA = Path(__file__).parent / "data" / "usages"


def test_a_nix_paths_extensions_and_words_are_not_the_changes_names():
    """The real diff of t-92b45b's review: ``../pyproject.toml`` and ``../flake.lock`` were read
    as the attributes `toml` and `lock`, and ``../skills`` made `skills` rank as a new name,
    so they took the room of `HOME`, which the author's checklist named."""
    diff = (DATA / "package-nix-266.diff").read_text()
    reads = {t.pattern: t for t in usages.terms(diff) if t.kind == "read"}
    assert not {"toml", "lock", "nix"} & set(reads)
    # `unions` is new here but a plain word: it goes after identifiers that aren't new (t-d7d1b7).
    assert {"toSource", "fileset", "pytestCheckHook"} <= set(reads)
    added = usages._added(diff)
    assert not {"skills", "src", "toml", "lock", "LICENSE"} & added
    assert {"toSource", "unions", "intersection", "hasExt"} <= added
    found = {t.pattern: t for t in usages.terms(diff, mention=["skills", "HOME", "unions"])}
    assert not found["skills"].sharp and not found["HOME"].sharp
    assert found["unions"].kind == "mentioned" and found["unions"].sharp


def test_only_a_paths_extension_is_not_an_attribute_read():
    """codex-2: ``self.conn.lock`` is a read, whatever its name; a path's ``.jsonl`` isn't."""
    diff = ("diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1 +1,3 @@\n x = 1\n"
            "+with self.conn.lock: settings = cfg.toml\n"
            "+FIXTURE = load(../fixture.jsonl, ~/x/y.yaml, HEAD:./z.json, https://e.com/a.html?q=v.json#f.ini)\n"
            "+rate = len(items)/cfg.window + sizes[0]/target.width\n")
    # antigravity-1: a division after a bracket is no path.
    assert {t.pattern for t in usages.terms(diff) if t.kind == "read"} == {"conn", "lock", "toml", "window", "width"}


def test_paths_and_urls_add_no_names_but_code_operands_do():
    """codex-3: a division's operands are code; a URL's query and fragment are its own."""
    diff = ("diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1,2 @@\n x\n"
            "+The new_option key.\n"
            "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1 +1,4 @@\n x = 1\n"
            "+URL = \"https://example.com/get?artifact=review_report#build_status\"\n"
            "+ratio = subtotal/normalizer + total//divisor\n"
            "+DIRS = [ ../skills ./local_dir ~/home_dir host:~/host_dir ]\n"
            "+scale = (a + b)/normalizer\n")
    added = usages._added(diff)
    assert {"URL", "ratio", "subtotal", "normalizer", "total", "divisor", "DIRS"} <= added
    assert not {"new_option", "example", "https", "artifact", "review_report", "build_status", "skills",
                "local_dir", "home_dir", "host_dir"} & added


def test_long_lines_are_scanned_quickly():
    """codex-1: a long run with no slash (or one of a scheme's letters) is matched in one pass.  And
    a long chain of attributes is read in one pass too (it took 8 s before)."""
    import time
    for run in ("a" * 65536, "a+" * 32768, "a." * 32768, "/" * 65536, "a:" * 32768, "../" * 20000):
        diff = f"diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1 +1,2 @@\n x = 1\n+s = \"{run}\"\n"
        started = time.process_time()  # the work's own time: a busy build host stretches the clock's
        usages._added(diff)
        usages.terms(diff)
        assert time.process_time() - started < 0.5, run[:4]


def test_words_backticked_as_words_are_not_searched():
    """t-bc3975: `earlier` (the verdict's key, 314 hits) and `building` (a quoted log line).
    `cache` stays: in that review of a CI cache, its hits were where the reviewer read."""
    notes = ["Settle codex-1 in `earlier`.", "The log shows `building` and `copying path`.", "The `cache` step."]
    assert usages.mentioned(notes) == ["cache"]


def test_class_attributes_and_private_constants_are_searched(tmp_path):
    """#235, #246: a changed class attribute (an adapter's ``recipe``) was searched as its class,
    and a private module constant (``_TICKED = re.compile(...)``) not at all."""
    before = ('import re\n_TICKED = re.compile("a")\nVISIBLE = 1\n\n\nclass Adapter:\n    recipe = "old"\n'
              '    first, second = 1, 2\n    shown: bool = False\n\n    def run(self):\n        return self.recipe\n')
    after = before.replace('"a"', '"b"').replace('"old"', '"new"').replace("1, 2", "3, 4")
    repo, head, diff = change(tmp_path, {"a.py": before}, {"a.py": after})
    got = {t.pattern: t for t in usages.terms(diff, scopes=usages.pinned_python(repo, head, diff))}
    assert got["_TICKED"].kind == "defined"
    assert got["recipe"].kind == "field" and got["recipe"].owner == "Adapter"
    # A tuple target names no one attribute: the line still touches its class.
    assert got["Adapter"].kind == "enclosing"
    assert kinds(repo, head, diff) == {"_TICKED": "defined", "recipe": "field", "Adapter": "enclosing"}
    # codex-4: so does an attribute whose name isn't worth a search (`name`, `url`, a dunder).
    for line in ('name = "old"', 'url = "old"', '__slots__ = ("old",)'):
        cls = f"class Settings:\n    {line}\n\n    def get(self):\n        return 1\n"
        repo, head, diff = change(tmp_path / line[:3], {"s.py": cls}, {"s.py": cls.replace("old", "new")})
        assert kinds(repo, head, diff) == {"Settings": "enclosing"}, line
