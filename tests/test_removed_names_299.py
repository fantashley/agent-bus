"""#299: the names a change removes (not only its removed calls) are searched at the head, so a
reviewer that can't search sees whether anything still points at them."""
from agent_bus import prompts, usages

from test_usage_defs import change

# fantashley/dotfiles#194 (t-abacb6), cut down: two flake inputs removed from the inputs, the
# outputs' argument set, hmSpecialArgs and a Home Manager module's arguments.
FLAKE = '''{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    claude-code.url = "github:sadjow/claude-code-nix";
    codex-cli = {
      url = "github:sadjow/codex-cli-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };
  outputs = { self, nixpkgs, claude-code, codex-cli, ... }@inputs:
    let
      hmSpecialArgs = { inherit claude-code codex-cli; };
    in { };
}
'''
AGENTS = '''{
  pkgs,
  claude-code,
  codex-cli,
  ...
}:
{
  home.packages = [ claude-code.packages.x86_64-linux.default codex-cli.packages.x86_64-linux.default ];
}
'''
BEFORE = {"flake.nix": FLAKE, "home/agents.nix": AGENTS,
          "home/editor.nix": "{ pkgs, claude-code, ... }:\n{\n  programs.helix.package = claude-code.helix;\n}\n"}
AFTER = {"flake.nix": FLAKE.replace('''    claude-code.url = "github:sadjow/claude-code-nix";
    codex-cli = {
      url = "github:sadjow/codex-cli-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
''', "").replace("claude-code, codex-cli, ", "").replace("inherit claude-code codex-cli; ", ""),
         # Packaged by nixpkgs now: an attribute of pkgs, not the removed input.
         "home/agents.nix": "{\n  pkgs,\n  ...\n}:\n{\n  home.packages = [ pkgs.claude-code ];\n}\n",
         "home/editor.nix": BEFORE["home/editor.nix"]}


def test_removed_flake_inputs_are_searched_for_what_still_uses_them(tmp_path):
    repo, head, diff = change(tmp_path, BEFORE, AFTER)
    assert "-  outputs = { self, nixpkgs, claude-code, codex-cli, ... }@inputs:" in diff
    assert "-  codex-cli,\n" in diff and "+  home.packages = [ pkgs.claude-code ];" in diff
    assert [n for n, bound, _ in usages.removed_names(diff) if bound] == ["claude-code", "codex-cli"]
    found = {t.pattern: t.kind for t in usages.terms(diff, scopes=usages.pinned_python(repo, head, diff))}
    assert found["claude-code"] == found["codex-cli"] == "gone"
    # Nothing after a dot (``.packages``, ``.x86_64-linux``), nor Nix keywords and common words.
    assert not {"x86_64-linux", "inherit", "inputs", "follows", "self", "nixpkgs"} & set(found)
    text, _, _ = usages.note(repo, head, diff)
    # A module the change missed still takes the input; and the one with none left is one line.
    assert "claude-code (a name the change removes: where it is still used; 3 hits in 2 files):" in text
    assert "  home/editor.nix:1: { pkgs, claude-code, ... }:" in text
    assert "\ncodex-cli (a name the change removes): no uses left at head\n" in text


def test_a_name_an_added_line_still_has_is_not_removed():
    diff = ("diff --git a/m.nix b/m.nix\n--- a/m.nix\n+++ b/m.nix\n@@ -1,3 +1,3 @@\n"
            "-{ pkgs, agent-bus, ... }:\n+{ pkgs, agent-bus, extra-thing, ... }:\n"
            "-  shellAlias = agent-bus.bin;\n+  shellAlias = extra-thing.bin;\n")
    assert usages.removed_names(diff) == []
    # Comments, strings and paths name nothing removed.
    diff = ("diff --git a/m.nix b/m.nix\n--- a/m.nix\n+++ b/m.nix\n@@ -1,3 +1,1 @@\n"
            "-  # the stale-input-name note\n-  src = \"github:owner/repo-name\";\n-  dir = ../some-folder;\n"
            "+  x = 1;\n")
    assert usages.removed_names(diff) == []


def test_python_removals_imports_and_deleted_definitions(tmp_path):
    before = {"src/q.py": "def park_on_quota(t):\n    pass\n\n\ndef old_helper(t):\n    pass\n",
              "src/review.py": "from .q import (\n    park_on_quota,\n    old_helper,\n)\n"
                               "from .cfg import RETRY_LIMIT\n\n\n"
                               "def review(t):\n    if t.retries > RETRY_LIMIT:\n        return t.stale_marker\n"
                               "    return park_on_quota(t)\n",
              "src/other.py": "from .q import old_helper\n\n\ndef other(t):\n    return old_helper(t)\n"}
    after = dict(before, **{
        "src/q.py": "def park_on_quota(t):\n    pass\n",
        "src/review.py": "from .q import (\n    park_on_quota,\n)\n\n\ndef review(t):\n    return park_on_quota(t)\n"})
    repo, head, diff = change(tmp_path, before, after)
    found = {t.pattern: t for t in usages.terms(diff, scopes=usages.pinned_python(repo, head, diff))}
    # The deleted function is a changed definition the change removes; the import, the constant
    # and the attribute only the removed lines read are names it removes.
    assert found["old_helper"].kind == "defined" and found["old_helper"].gone
    assert found["RETRY_LIMIT"].kind == "gone"
    assert found["stale_marker"].kind == "gone_use" and found["retries"].kind == "gone_use"
    assert "park_on_quota" not in found and "review" in found and not found["review"].gone
    text, _, _ = usages.note(repo, head, diff)
    assert "old_helper (a definition the change removes: where it is still used; 2 hits in 1 file):" in text
    assert "  src/other.py:5 (in other 4-5): return old_helper(t)" in text
    assert "RETRY_LIMIT (a name the change removes): no uses left at head" in text
    assert "stale_marker (a name the change removes): no uses left at head" in text


def test_generic_words_are_dropped_and_the_names_capped():
    lines = "".join(f"-  removed-binding-{i} = {{ path = 1; config = 2; }};\n" for i in range(20))
    diff = ("diff --git a/m.nix b/m.nix\n--- a/m.nix\n+++ b/m.nix\n@@ -1,21 +1,1 @@\n"
            f"{lines}-  value-of-repo = repo;\n+  kept = 1;\n")
    names = [n for n, _, _ in usages.removed_names(diff)]
    assert names[:2] == ["removed-binding-0", "removed-binding-1"] and "repo" not in names
    assert not {"path", "config", "kept"} & set(names)
    gone = [t for t in usages.terms(diff) if t.kind in ("gone", "gone_use")]
    assert len(gone) == usages.MAX_GONE


def test_removed_names_get_room_before_generic_reads_and_mentions():
    u = usages.Usages(names=["helper", "refs", "codex-cli", "used_attr"],
                      hits={"helper": [("a.py", 1, "helper")] * 3, "refs": [("a.py", 2, "refs")],
                            "codex-cli": [("b.nix", 1, "codex-cli")] * 5, "used_attr": [("a.py", 3, "x")] * 4})
    u.terms = {"helper": usages.Term("helper", "mentioned"), "refs": usages.Term("refs", "read"),
               "codex-cli": usages.Term("codex-cli", "gone", sharp=True),
               "used_attr": usages.Term("used_attr", "gone_use", sharp=True)}
    assert usages._ranked(u) == ["codex-cli", "used_attr", "refs", "helper"]


def test_the_prompt_stays_bounded_on_a_large_removal(tmp_path):
    """A removed module's every binding: at most MAX_GONE more names, each one line when unused."""
    big = "{ pkgs, ... }:\n{\n" + "".join(f"  option-number-{i} = pkgs.thing-{i};\n" for i in range(400)) + "}\n"
    repo, head, diff = change(tmp_path, {"big.nix": big, "keep.nix": "{ }\n"}, {"big.nix": None, "keep.nix": "{ }\n"})
    found = [t for t in usages.terms(diff) if t.kind in ("gone", "gone_use")]
    assert len(found) == usages.MAX_GONE
    text, _, _ = usages.note(repo, head, diff)
    assert text.count("no uses left at head") == usages.MAX_GONE and len(text) < 1_000


def test_the_usages_prompt_names_the_removed_names():
    assert "the names and calls it removes" in prompts.USAGES


def _diff(path, minus, plus, ctx=""):
    body = "".join(f"-{x}\n" for x in minus) + "".join(f"+{x}\n" for x in plus) + "".join(f" {x}\n" for x in ctx)
    n = len(minus) + len(ctx)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{n} +1,{len(plus) + len(ctx)} @@\n{body}"


def test_a_bare_python_reference_is_a_removed_name_but_locals_and_calls_are_not():
    """codex-1: `return legacy_handler` replaced is searched; a local, a parameter, a keyword
    argument and a call (#196's) are not."""
    names = [n for n, _, _ in usages.removed_names(_diff("src/m.py", [
        "    return legacy_handler", "    for entry_item in things_list:",
        "        total_sum = other_helper(entry_item, keyword_arg=1)", "def gone_thing(param_name):",
        "    makes everything worse, says a docstring"], ["    return replacement_handler"]))]
    assert "legacy_handler" in names and "things_list" in names
    assert not {"entry_item", "total_sum", "other_helper", "keyword_arg", "gone_thing", "param_name"} & set(names)
    assert not {"makes", "everything", "worse", "says", "docstring"} & set(names)  # prose words
    # codex-5: still on an unchanged line, it is still searched (that line is a hit); and a local
    # of that name in another file's removed lines doesn't hide it.
    assert usages.removed_names(_diff("src/m.py", ["    x = legacy_handler"], [], ["y = legacy_handler"])) == [
        ("legacy_handler", False, False)]
    two = (_diff("src/m.py", ["    return legacy_handler"], ["    return None"])
           + _diff("src/n.py", ["    legacy_handler = 1"], ["    pass"]))
    assert ("legacy_handler", False, False) in usages.removed_names(two)


def test_a_parsed_python_files_removed_lines_use_the_names_its_ast_loads(tmp_path):
    """codex-1: `return normalize` replaced is searched (a plain word, read from the parsed
    file); a docstring's words, a call, a parameter and a local are not."""
    before = {"src/m.py": 'def run(item):\n    """Makes everything\n    worse, says a docstring."""\n'
                          "    value_x = helper(item)\n    return normalize\n",
              "src/n.py": "from .m import normalize\n"}
    after = dict(before, **{"src/m.py": "def run(item):\n    return None\n"})
    repo, head, diff = change(tmp_path, before, after)
    scopes = usages.pinned_python(repo, head, diff)
    names = [n for n, _, _ in usages.removed_names(diff, scopes)]
    assert "normalize" in names
    assert not {"Makes", "everything", "worse", "says", "docstring", "helper", "item", "value_x"} & set(names)
    text, _, _ = usages.note(repo, head, diff)
    assert "normalize (a name the change removes: where it is still used; 1 hit in 1 file):" in text


def test_a_dotted_flake_input_binding_is_removed_though_nixpkgs_has_the_name():
    """codex-2: `inputs.codex-cli.url = ...` removed, `pkgs.codex-cli` added."""
    diff = _diff("flake.nix", ['  inputs.codex-cli.url = "github:o/codex-cli-nix";'], ["  x = [ pkgs.codex-cli ];"])
    assert ("codex-cli", True, False) in usages.removed_names(diff)
    # The same attribute path set again keeps it.
    diff = _diff("home.nix", ["  home.packages = [ a-pkg ];"], ["  home.packages = [ ];"])
    assert "packages" not in [n for n, _, _ in usages.removed_names(diff)]


def test_an_added_comment_or_string_keeps_nothing():
    """codex-3."""
    for plus in ("# No longer import legacy_handler", 'handler = "legacy_handler"'):
        diff = _diff("src/m.py", ["from hooks import legacy_handler"], [plus])
        assert ("legacy_handler", True, False) in usages.removed_names(diff)


def test_a_hyphenated_name_is_not_found_inside_a_longer_one(tmp_path):
    """codex-4: `stale-input` removed, only `pkgs.stale-input-next` and `pkgs.stale-input` left."""
    before = {"flake.nix": "{ stale-input, ... }:\n{ }\n", "m.nix": "{ pkgs }:\n[ pkgs.stale-input-next ]\n",
              "n.nix": "{ pkgs }:\n[ pkgs.stale-input ]\n"}
    repo, head, diff = change(tmp_path, before, dict(before, **{"flake.nix": "{ ... }:\n{ }\n"}))
    text, _, _ = usages.note(repo, head, diff)
    assert "stale-input (a name the change removes: where it is still used; 1 hit in 1 file):" in text
    assert "n.nix:2" in text and "m.nix" not in text


def test_a_nix_files_added_and_unchanged_lines_are_read_with_its_own_names():
    """antigravity-1: `stale-next` keeps no `stale`, nor `pkgs.codex-cli` a removed `cli`."""
    diff = _diff("m.nix", ["  stale-thing = { };"], ["  stale-thing-next = { };"], ["  x = pkgs.stale-thing-old;"])
    assert ("stale-thing", True, False) in usages.removed_names(diff)


def test_hyphen_boundaries_follow_the_file_and_quotes_are_no_name_characters(tmp_path):
    """antigravity-2: `cfg['stale-input']` and a quoted YAML key are uses; a Nix
    `pkgs.helixed-themes` is no use of `helixed`."""
    before = {"flake.nix": "{ stale-input, helixed, ... }:\n{ }\n", "a.py": "x = cfg['stale-input']\n",
              "b.nix": "[ pkgs.helixed-themes ]\n", "c.yml": "'stale-input': true\n"}
    repo, head, diff = change(tmp_path, before, dict(before, **{"flake.nix": "{ ... }:\n{ }\n"}))
    text, _, _ = usages.note(repo, head, diff)
    assert "stale-input (a name the change removes: where it is still used; 2 hits in 2 files):" in text
    assert "helixed (a name the change removes): no uses left at head" in text


def test_every_dotted_path_of_a_removed_attribute_counts():
    """antigravity-3: a kept `programs.codex-cli` doesn't keep a removed `inputs.codex-cli`."""
    diff = (_diff("agents.nix", ["  programs.codex-cli.package = inputs.codex-cli.default;"],
                  ["  programs.codex-cli.package = pkgs.codex-cli;"])
            + _diff("flake.nix", ['  inputs.codex-cli.url = "github:o/r";'], ["  x = 1;"]))
    assert "codex-cli" in [n for n, _, _ in usages.removed_names(diff)]


def test_a_nix_merge_line_is_code_and_a_lambda_body_binds_nothing():
    """antigravity-4, antigravity-6."""
    assert "stale-input" in [n for n, _, _ in usages.removed_names(
        _diff("m.nix", ["  // { inherit stale-input; }"], ["  // { }"]))]
    assert "legacy_handler" in [n for n, _, _ in usages.removed_names(
        _diff("m.py", ["    f = lambda x: helper(x, legacy_handler)"], ["    f = None"]))]


def test_a_long_dotted_name_costs_no_more_than_the_removed_paths_need():
    """codex-6: only the removed bindings' dotted paths are looked for, as long as theirs."""
    import time
    chain = ".".join(f"seg{i}" for i in range(400))
    diff = _diff("m.nix", ["  inputs.codex-cli.url = 1;"], [f"  x = {chain};"] * 50)
    start = time.monotonic()
    assert "codex-cli" in [n for n, _, _ in usages.removed_names(diff)]
    assert time.monotonic() - start < 2


def test_a_parsed_files_removed_lines_keep_the_asts_scoping(tmp_path):
    """antigravity-7: `stale_marker = t.stale_marker` and a parameter of the same name in another
    function hide nothing; antigravity-8: a multi-line import's removed item is a removed name."""
    before = {"src/m.py": "from .cfg import (\n    RETRY_LIMIT,\n    OTHER_LIMIT,\n)\n\n\n"
                          "def run(t):\n    stale_marker = t.stale_marker\n    return normalize\n\n\n"
                          "def g(normalize):\n    return normalize\n",
              "src/n.py": "x = t.stale_marker\n"}
    after = dict(before, **{"src/m.py": "from .cfg import (\n    OTHER_LIMIT,\n)\n\n\n"
                                        "def run(t):\n    return None\n\n\ndef g(other):\n    return other\n"})
    repo, head, diff = change(tmp_path, before, after)
    names = [n for n, _, _ in usages.removed_names(diff, usages.pinned_python(repo, head, diff))]
    assert {"stale_marker", "normalize", "RETRY_LIMIT"} <= set(names)


def test_a_nested_scopes_names_hide_nothing_in_the_function(tmp_path):
    """codex-5: a comprehension's target, a nested function's parameter and a `global`
    assignment don't make a function's `normalize` its own."""
    body = ("def run(records):\n    values = [normalize for normalize in records]\n"
            "    def inner(normalize):\n        return normalize\n    return normalize\n\n\n"
            "def setter():\n    global marker_value\n    marker_value = 1\n    return marker_value\n")
    before = {"src/m.py": body, "src/n.py": "from .m import normalize, marker_value\n"}
    after = dict(before, **{"src/m.py": body.replace("    return normalize\n\n", "    return None\n\n")
                                            .replace("    return marker_value\n", "    return None\n")})
    repo, head, diff = change(tmp_path, before, after)
    names = [n for n, _, _ in usages.removed_names(diff, usages.pinned_python(repo, head, diff))]
    assert {"normalize", "marker_value"} <= set(names)


def test_long_changed_dotted_bindings_stay_linear():
    """codex-6: a long dotted binding changed on both sides."""
    import time
    old = ".".join(f"a{i}" for i in range(20_000))
    new = ".".join(f"a{i}" for i in range(19_999)) + ".b"
    diff = _diff("m.nix", [f"  {old} = 1;"], [f"  {new} = 1;"])
    start = time.process_time()  # the work's own time: a busy build host stretches the clock's
    usages.terms(diff)
    assert time.process_time() - start < 2


def test_what_a_scope_reads_in_its_enclosing_scope_is_the_enclosing_scopes(tmp_path):
    """codex-5: a comprehension's first iterable, a default and a decorator are read where the
    comprehension or function sits, so its own names don't hide them."""
    body = ("def run(items):\n    return [normalize for normalize in normalize]\n\n\n"
            "def other():\n    def inner(default_value=default_value):\n        return default_value\n"
            "    return inner\n")
    before = {"src/m.py": body, "src/n.py": "from .m import normalize, default_value\n"}
    after = dict(before, **{"src/m.py": "def run(items):\n    return None\n\n\n"
                                        "def other():\n    return None\n"})
    repo, head, diff = change(tmp_path, before, after)
    names = [n for n, _, _ in usages.removed_names(diff, usages.pinned_python(repo, head, diff))]
    assert {"normalize", "default_value"} <= set(names)
