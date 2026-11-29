"""#212: definitions with their line ranges, mentioned and read names looked up as definitions
in a review too, and a very common name's line starting at the changed files' hits."""
from agent_bus import usages

from test_usage_defs import change

SERVICE = '''import functools


class Service:
    @functools.cache
    def poll(self, thread):
        x = 1
        return x

    @property
    def follower(self):
        return None


def wait_timeout(t):
    return t
'''


def test_a_python_definition_is_listed_with_its_lines_decorators_included(tmp_path):
    repo, head, _ = change(tmp_path, {}, {"src/service.py": SERVICE, "web/a.js": "function poll(x) {\n}\n"})
    found, cut = usages.definitions(repo, head, ["poll", "wait_timeout", "Service"])
    assert not cut
    assert found == {"poll": [("src/service.py", 5, 8), ("web/a.js", 1, None)],
                     "wait_timeout": [("src/service.py", 15, 16)],
                     "Service": [("src/service.py", 4, 12)]}
    text = usages.render(usages.Usages(), defs=found)
    assert "  poll: src/service.py:5-8, web/a.js:1\n" in text
    assert "  wait_timeout: src/service.py:15-16\n" in text


def test_a_reviews_mentioned_and_read_names_get_their_definitions(tmp_path):
    # The author names a reader in an unchanged file; the added lines read a property.
    before = {"src/service.py": SERVICE, "src/caller.py": "def go(svc):\n    return 1\n"}
    after = {"src/service.py": SERVICE,
             "src/caller.py": "def go(svc):\n    f = svc.follower\n    return wait_timeout(f)\n"}
    repo, head, diff = change(tmp_path, before, after)
    text, _, _ = usages.note(repo, head, diff, mention=["poll"])
    defs = text[text.index("are defined (first-last line):"):]
    # The call first, then the mentioned and read names.
    assert defs.index("  wait_timeout: src/service.py:15-16\n") < defs.index("  poll: src/service.py:5-8\n")
    assert "  follower: src/service.py:10-12\n" in defs


def test_a_very_common_names_line_starts_at_the_changed_files():
    hits = ([(f"src/busy{i}.py", ln, "where(x)") for i in range(8) for ln in range(1, 20)]
            + [("src/changed.py", 7, "where(x)")])
    u = usages.Usages(names=["where"], hits={"where": hits})
    text = usages.render(u, changed={"src/changed.py"})
    # The busiest files are still named by count; the lines to start at are the changed file's first.
    assert "most in src/busy0.py (19), src/busy1.py (19)" in text and "src/changed.py (1)" not in text
    assert "; first at src/changed.py:7; src/busy0.py:1" in text
    # Without a changed file among the hits, the busiest first as before.
    assert "; first at src/busy0.py:1" in usages.render(u)


def test_a_multiline_decorator_and_a_one_line_definition(tmp_path):
    # codex-4: the decorator's "@" is above its expression's first line; codex-5: a parsed
    # one-line definition is still a range.
    source = "@(\n    deco\n)\ndef helper():\n    pass\n\n\ndef stub(): ...\n"
    repo, head, _ = change(tmp_path, {}, {"src/h.py": source})
    found, _ = usages.definitions(repo, head, ["helper", "stub"])
    assert found == {"helper": [("src/h.py", 1, 5)], "stub": [("src/h.py", 8, 8)]}
    assert "  stub: src/h.py:8-8\n" in usages.render(usages.Usages(), defs=found)


def test_a_name_kept_as_another_kind_of_term_is_still_looked_up(tmp_path):
    # codex-1: a removed call the author also mentions, and a read of a name the diff edits
    # (a changed Adapter.follower reading service.follower), still get their definitions.
    lib = "def fetch_reader():\n    return 1\n"
    adapter = "class Adapter:\n    @property\n    def follower(self):\n        return {}\n"
    before = {"src/service.py": SERVICE, "src/lib.py": lib, "src/adapter.py": adapter,
              "src/use.py": "def use():\n    return fetch_reader()\n"}
    after = {**before, "src/use.py": "def use():\n    return 2\n",
             "src/adapter.py": adapter.replace("{}", "self.service.follower")}
    repo, head, diff = change(tmp_path, before, after)
    text, _, _ = usages.note(repo, head, diff, mention=["fetch_reader"])
    defs = text[text.index("are defined (first-last line):"):]
    assert "  fetch_reader: src/lib.py:1-2\n" in defs
    assert "src/service.py:10-12" in defs


def test_the_extra_names_cant_cut_the_calls_search(tmp_path, monkeypatch):
    # codex-2: the mentioned and read names are searched on their own, after the calls'.
    repo, head, diff = change(tmp_path, {"src/service.py": SERVICE, "src/c.py": "def go():\n    return 1\n"},
                              {"src/service.py": SERVICE, "src/c.py": "def go():\n    return wait_timeout(1)\n",
                               "web/big.js": "function noisy() {}" * 50 + "\n"})
    seen = []
    real = usages.definitions
    monkeypatch.setattr(usages, "definitions", lambda r, h, names: seen.append(list(names)) or real(r, h, names))
    text, _, _ = usages.note(repo, head, diff, mention=["noisy"])
    assert seen == [["wait_timeout"], ["noisy"]]
    assert "  wait_timeout: src/service.py:15-16\n" in text and "  noisy: web/big.js:1\n" in text


def test_a_changed_files_line_is_given_even_with_a_long_path():
    # codex-3: a changed file whose path doesn't fit the sample's room was skipped.
    long = "src/main/java/" + "x" * 80 + "/Changed.java"
    hits = [("src/busy.py", ln, "where(x)") for ln in range(1, 110)] + [(long, 3, "where(x)")]
    text = usages.render(usages.Usages(names=["where"], hits={"where": hits}), changed={long})
    assert f"; first at {long}:3" in text


def test_the_names_searched_above_are_looked_up_first(tmp_path):
    # antigravity-1: eight mentions of the diff's own names and calls came before an unchanged
    # reader and a constant-like name, and used up the mentions' cap.
    own = "".join(f"def own_{i}():\n    return wait_timeout({i})\n\n\n" for i in range(8))
    before = {"src/service.py": SERVICE, "src/reader.py": "def the_reader():\n    return 1\n",
              "src/k.py": "def LIMIT_VALUE():\n    return 2\n", "src/own.py": "def own_0():\n    return 0\n"}
    repo, head, diff = change(tmp_path, before, {**before, "src/own.py": own})
    mention = [f"own_{i}" for i in range(8)] + ["wait_timeout", "the_reader", "LIMIT_VALUE"]
    text, _, _ = usages.note(repo, head, diff, mention=mention)
    defs = text[text.index("are defined (first-last line):"):]
    assert "  the_reader: src/reader.py:1-2\n" in defs and "  LIMIT_VALUE: src/k.py:1-2\n" in defs


def test_a_bom_or_cr_lines_dont_hide_the_decorator():
    # antigravity-2: lines as ast numbers them, after a byte order mark.
    sc = usages.py_scopes("\ufeff@(\n    deco\n)\ndef f():\n    pass\n")
    assert sc.spans[4] == (1, 5)
    sc = usages.py_scopes("x = 1\r@(\r    deco\r)\rdef g():\r    pass\r")
    assert sc.spans[5] == (2, 6)


def test_only_names_searched_above_are_looked_up(tmp_path, monkeypatch):
    # codex-6: a mention past the cap (no usage entry of its own) isn't looked up either, so it
    # can't cut the search for the ones that are.
    repo, head, _ = change(tmp_path, {}, {"src/m.py": "".join(f"def name_{i}():\n    pass\n" for i in range(9))})
    seen = []
    real = usages.definitions
    monkeypatch.setattr(usages, "definitions", lambda r, h, names: seen.append(list(names)) or real(r, h, names))
    usages.note(repo, head, "", mention=[f"name_{i}" for i in range(9)], define=True)
    assert seen[-1] == [f"name_{i}" for i in range(usages.MAX_MENTIONED)]


def test_a_decorators_at_sign_far_above_its_expression():
    # codex-7: comment lines between the "@(" and its expression.
    source = "@(\n" + "    # note\n" * 19 + "    deco\n)\ndef f():\n    pass\n"
    assert usages.py_scopes(source).spans[23] == (1, 24)
