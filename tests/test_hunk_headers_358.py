"""#358: the diffs in a review prompt leave git's hunk-header context empty."""
from agent_bus.worker import bare_hunks, bare_range_hunks


def test_bare_hunks_empties_the_context_and_nothing_else():
    diff = ("diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n"
            "@@ -4,5 +4,5 @@ def a():\n x\n-@@ -1 +1 @@ kept\n+@@ -1 +1 @@ kept too\n @@ -2 +2 @@ context\n"
            "@@ -20 +20,2 @@\n-y\r\n+z\r\n+w\n"
            "@@ -30,0 +31 @@ export PATH=$PATH:/x\n+export PATH=$PATH:/x\n\\ No newline at end of file\n")
    assert bare_hunks(diff) == ("diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n"
                                "@@ -4,5 +4,5 @@\n x\n-@@ -1 +1 @@ kept\n+@@ -1 +1 @@ kept too\n @@ -2 +2 @@ context\n"
                                "@@ -20 +20,2 @@\n-y\r\n+z\r\n+w\n"
                                "@@ -30,0 +31 @@\n+export PATH=$PATH:/x\n\\ No newline at end of file\n")
    assert bare_hunks("") == "" and bare_hunks("@@ -1 +1 @@ x") == "@@ -1 +1 @@"


def test_bare_range_hunks_keeps_the_label_it_can_tell_from_the_context():
    text = ("1:  aaaaaaa ! 1:  bbbbbbb feat\n"
            "    @@ Metadata\n"
            "      ## Commit message ##\n"
            "    @@ f.py: x = 21\n"
            "    -@@ f.py: x = 21\n"
            "    +@@ f.py: x = 22\n"
            "     @@\n"
            "     +@@ -1 +1 @@ content line of the patch\n"
            "    @@ we: ird.txt: line 3\n"
            "    @@ we: ird.txt\n"
            "    @@ g.txt => h.txt: def b():\n"
            "      ## g.txt => h.txt ##\n"
            "    @@ unknown: def c():\n")
    assert bare_range_hunks(text, {"f.py", "we: ird.txt", "x"}) == (
        "1:  aaaaaaa ! 1:  bbbbbbb feat\n"
        "    @@ Metadata\n"
        "      ## Commit message ##\n"
        "    @@ f.py\n"
        "    -@@ f.py\n"
        "    +@@ f.py\n"
        "     @@\n"
        "     +@@ -1 +1 @@ content line of the patch\n"
        "    @@ we: ird.txt\n"
        "    @@ we: ird.txt\n"
        "    @@ g.txt => h.txt\n"
        "      ## g.txt => h.txt ##\n"
        "    @@\n")


def test_bare_range_hunks_drops_a_label_more_than_one_path_fits():
    # "f: line 19" is a path, and also "f" with the context "line 19" (codex-1).
    text = "    @@ f: line 19\n    @@ f: line 19: x\n    @@ f\n"
    assert bare_range_hunks(text, {"f", "f: line 19"}) == "    @@\n    @@\n    @@ f\n"
