"""Cheaper re-verification of the Claude launch gate (#32, agent-bus thread t-e886b1, item 2):
a refusal names exactly what changed since the last passing check, and a plugin counts in the
fingerprint by the content of the parts a peer turn can use, not by its version or commit
(Claude Code 2.1.345, live probe docs/probes/claude_plugin_probe.py)."""
import json
import os

import pytest

from agent_bus import config as cfg
from agent_bus import doctor, isolation
from agent_bus.peers import adapter
from conftest import pass_isolation
from test_debrief_gone_344 import set_repos
from test_claude_gate_32 import (claude_gated, config_dir, discussion, fingerprint, gate, init, install,  # noqa: F401
                                 outcome, policy, settings)

SKILL = {"skills/s/SKILL.md": "one", "commands/c.md": "one", "hooks/hooks.json": "{}", ".mcp.json": "{}",
         "README.md": "one", "LICENSE": "one"}


def lines(env):
    return doctor.format_report(doctor.report(env["bus"], cfg.Config.load(), "/", only="claude"))


# ------------------------------------------------------------- what counts of a plugin

def test_a_version_or_commit_bump_alone_keeps_the_fingerprint(claude_gated):
    install(claude_gated, files={**SKILL, "agents/a.md": "same"})
    fp = fingerprint(claude_gated)
    # Its install path moves with the version too (cache/<plugin>/<version>), and its skills,
    # commands, hooks, MCP servers, README and LICENSE all change: none of them counts.
    install(claude_gated, version="2.0", sha="def", files={**{k: "two" for k in SKILL}, "agents/a.md": "same"})
    assert fingerprint(claude_gated) == fp
    assert policy()["plugin_about"][0]["version"] == "2.0"


@pytest.mark.parametrize("part", ["agents/a.md", "settings.json", "output-styles/s.md", "themes/t.json",
                                  "workflows/w.md", "scripts/run.sh", ".claude-plugin/icon.png"])
def test_a_part_a_turn_can_use_counts(claude_gated, part):
    install(claude_gated, files={part: "one"})
    fp = fingerprint(claude_gated)[0]
    install(claude_gated, files={part: "two"})
    assert fingerprint(claude_gated)[0] != fp


@pytest.mark.parametrize("key, value", [("lspServers", {"x": {"command": "x"}}), ("agents", "./agents/"),
                                        ("userConfig", {"k": {}}), ("dependencies", ["q"])])
def test_a_manifest_key_a_turn_can_use_counts_but_its_metadata_doesnt(claude_gated, key, value):
    root = install(claude_gated)
    man = root / ".claude-plugin" / "plugin.json"
    fp = fingerprint(claude_gated)[0]
    man.write_text(json.dumps({**json.loads(man.read_text()), "description": "new", "author": {"name": "x"},
                               "hooks": "./hooks/other.json", "mcpServers": {"s": {"command": "s"}}}))
    assert fingerprint(claude_gated)[0] == fp
    man.write_text(json.dumps({**json.loads(man.read_text()), key: value}))
    assert fingerprint(claude_gated)[0] != fp


@pytest.mark.parametrize("executor", [{"bin/tool": "x"}, {"monitors/monitors.json": "[]"}, {".lsp.json": "{}"}])
def test_a_plugin_that_starts_processes_keeps_every_file_in(claude_gated, executor):
    """An LSP server, a monitor or a bin/ tool could run any file of the plugin."""
    install(claude_gated, files={**executor, "skills/s/SKILL.md": "one"})
    fp = fingerprint(claude_gated)[0]
    install(claude_gated, files={**executor, "skills/s/SKILL.md": "two"})
    assert fingerprint(claude_gated)[0] != fp


def test_a_part_declared_inside_a_left_out_folder_keeps_it_in(claude_gated):
    root = install(claude_gated, files={"skills/agents/a.md": "one"})
    man = root / ".claude-plugin" / "plugin.json"
    man.write_text(json.dumps({**json.loads(man.read_text()), "agents": "./skills/agents/"}))
    fp = fingerprint(claude_gated)[0]
    (root / "skills" / "agents" / "a.md").write_text("two")
    assert fingerprint(claude_gated)[0] != fp


@pytest.mark.parametrize("name", ["manifest", "marketplace entry"])
def test_a_file_named_like_a_manifest_part_cant_stand_in_for_it(claude_gated, name):
    """codex-1 on PR #362"""
    root = install(claude_gated, files={name: "same"})
    man = root / ".claude-plugin" / "plugin.json"
    fp = fingerprint(claude_gated)[0]
    man.write_text(json.dumps({**json.loads(man.read_text()), "lspServers": {"x": {"command": "x"}}}))
    assert fingerprint(claude_gated)[0] != fp


def test_a_link_counts_by_its_targets_content(claude_gated):
    """codex-2 on PR #362: an executable a plugin links to, inside its folder."""
    root = install(claude_gated, files={"scripts/impl": "one"})
    (root / "bin").mkdir()
    (root / "bin" / "tool").symlink_to("../scripts/impl")
    fp = fingerprint(claude_gated)[0]
    assert policy()["unaccounted"] == []
    (root / "scripts" / "impl").write_text("two")
    assert fingerprint(claude_gated)[0] != fp


@pytest.mark.parametrize("target", ["outside", "folder", "missing"])
def test_a_link_whose_content_cant_be_taken_in_is_refused(claude_gated, tmp_path, target):
    root = install(claude_gated, files={"agents/a.md": "x"})
    (tmp_path / "outside").write_text("x")
    to = {"outside": tmp_path / "outside", "folder": root / "agents", "missing": root / "nothing"}[target]
    (root / "agents" / "link").symlink_to(to)
    assert any("has a link (agents/link)" in w for w in policy()["unaccounted"])


def test_a_folder_that_cant_be_listed_is_refused(claude_gated):
    """codex-3 on PR #362: os.walk would skip it without a word."""
    root = install(claude_gated, files={"agents/deep/a.md": "x"})
    (root / "agents" / "deep").chmod(0)
    try:
        assert any("p@m's files can't all be read (PermissionError)" in w for w in policy()["unaccounted"])
    finally:
        (root / "agents" / "deep").chmod(0o755)


def test_each_installation_is_named_with_its_own_version(claude_gated):
    """codex-5 on PR #362"""
    plugins = config_dir(claude_gated) / "plugins"
    user = install(claude_gated, version="1.0", files={"agents/a.md": "one"})
    project = install(claude_gated, version="5.0", scope="project", record={"projectPath": "/r"})
    listing = json.loads((plugins / "installed_plugins.json").read_text())
    listing["plugins"]["p@m"] = [{"scope": "user", "installPath": str(user), "version": "1.0"},
                                 {"scope": "project", "projectPath": "/r", "installPath": str(project),
                                  "version": "5.0"}]
    (plugins / "installed_plugins.json").write_text(json.dumps(listing))
    pass_isolation(claude_gated, participant="claude")
    (user / "agents" / "a.md").write_text("two")
    man = user / ".claude-plugin" / "plugin.json"
    man.write_text(json.dumps({**json.loads(man.read_text()), "version": "1.1"}))
    assert gate(claude_gated)["changed"] == ["plugin p@m 1.0 -> 1.1: ./agents changed"]
    (project / "agents").mkdir()
    (project / "agents" / "b.md").write_text("x")
    assert "plugin p@m (project scope, /r): ./agents changed" in gate(claude_gated)["changed"]


def test_a_plugin_naming_files_outside_its_folder_is_refused(claude_gated):
    root = install(claude_gated)
    man = root / ".claude-plugin" / "plugin.json"
    man.write_text(json.dumps({**json.loads(man.read_text()), "agents": "../elsewhere/"}))
    assert any("names files outside its folder" in w for w in policy()["unaccounted"])


def test_a_local_marketplaces_plugin_is_read_where_claude_code_loads_it(claude_gated, tmp_path):
    """A directory marketplace's plugin loads in place, not from the install path its record
    names (which needn't exist): its entry's folder is the one taken in."""
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "m", "plugins": [{"name": "p", "source": "./plugins/p", "description": "d", "version": "9"}]}))
    (market / "plugins" / "p" / "agents").mkdir(parents=True)
    (market / "plugins" / "p" / "agents" / "a.md").write_text("one")
    root = install(claude_gated)
    (config_dir(claude_gated) / "plugins" / "known_marketplaces.json").write_text(json.dumps(
        {"m": {"source": {"source": "directory", "path": str(market)}, "installLocation": str(market)}}))
    assert policy()["plugin_about"][0]["root"] == str(market / "plugins" / "p")
    fp = fingerprint(claude_gated)[0]
    (root / ".claude-plugin" / "plugin.json").write_text("{}")  # the unused install path doesn't count
    assert fingerprint(claude_gated)[0] == fp
    (market / "plugins" / "p" / "agents" / "a.md").write_text("two")
    assert fingerprint(claude_gated)[0] != fp


def test_a_marketplace_entry_counts_without_its_metadata(claude_gated, tmp_path):
    """A plugin with no manifest of its own (``strict: false``) is its marketplace entry, LSP
    servers included (gopls-lsp)."""
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    entry = {"name": "p", "source": "./plugins/p", "strict": False, "lspServers": {"g": {"command": "gopls"}}}
    catalog = market / ".claude-plugin" / "marketplace.json"
    catalog.write_text(json.dumps({"plugins": [entry]}))
    install(claude_gated)
    (config_dir(claude_gated) / "plugins" / "known_marketplaces.json").write_text(json.dumps(
        {"m": {"source": {"source": "github", "repo": "o/r"}, "installLocation": str(market)}}))
    fp = fingerprint(claude_gated)[0]
    catalog.write_text(json.dumps({"plugins": [{**entry, "version": "2", "description": "x"}]}))
    assert fingerprint(claude_gated)[0] == fp
    catalog.write_text(json.dumps({"plugins": [{**entry, "lspServers": {"g": {"command": "other"}}}]}))
    assert fingerprint(claude_gated)[0] != fp
    catalog.write_text("{not json")
    assert any("marketplace m's catalog" in w for w in policy()["unaccounted"])


def test_synced_plugins_arent_fingerprinted(claude_gated):
    """Claude Code fetches them anew as each session starts: no check before a launch holds them."""
    d = config_dir(claude_gated) / "plugins" / "synced" / "bucket" / "s"
    (d / ".claude-plugin").mkdir(parents=True)
    (d / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "s"}))
    assert policy()["plugins"] == []


def test_claude_codes_own_bookkeeping_never_counts(claude_gated):
    root = install(claude_gated, files={"agents/a.md": "one"})
    fp = fingerprint(claude_gated)[0]
    (root / ".in_use").mkdir()
    (root / ".in_use" / "4242").write_text("")
    assert fingerprint(claude_gated)[0] == fp


# ------------------------------------------------------------- naming what changed

def test_a_plugin_only_change_names_the_plugin_its_parts_and_versions(claude_gated):
    install(claude_gated, files={"agents/a.md": "one"})
    pass_isolation(claude_gated, participant="claude")
    install(claude_gated, version="1.1", files={"agents/a.md": "two", "settings.json": "{}"})
    g = gate(claude_gated)
    assert not g["ok"]
    assert g["changed"] == ["plugin p@m 1.0 -> 1.1: ./agents, ./settings.json changed"]
    assert "plugin p@m 1.0 -> 1.1: ./agents, ./settings.json changed" in g["error"]
    assert "Run `agent-bus doctor --live --agent claude`" in g["error"]
    report = lines(claude_gated)
    assert "               - plugin p@m 1.0 -> 1.1: ./agents, ./settings.json changed" in report
    assert "               run `agent-bus doctor --live --agent claude`, then retry" in report
    # In an allow-listed repo, the command names it, as the refusal's does (#490).
    repo = str(claude_gated["tmp"] / "allowed")
    os.mkdir(repo)
    set_repos(claude_gated, [repo])
    report = doctor.format_report(doctor.report(claude_gated["bus"], cfg.Config.load(), repo, only="claude"))
    assert f"               run `agent-bus doctor --live --agent claude --repo {repo}`, then retry" in report


def test_added_and_removed_plugins_are_named(claude_gated):
    install(claude_gated, pid="old@m")
    pass_isolation(claude_gated, participant="claude")
    settings(claude_gated, enabledPlugins={"old@m": False})
    install(claude_gated, pid="new@m", version="3.0")
    g = gate(claude_gated)
    assert "plugin new@m added (3.0)" in g["changed"] and "plugin old@m removed" in g["changed"]
    assert "Claude Code's user settings: enabledPlugins" in g["changed"]


def test_a_binary_only_change_names_the_binary(claude_gated):
    pass_isolation(claude_gated, participant="claude")
    exe = isolation.peers.cli_identity(cfg.Config.load().peer_command("claude"), "/")[0]
    with open(os.path.realpath(exe), "a") as f:
        f.write("\n# rebuilt\n")
    g = gate(claude_gated)
    assert not g["ok"] and len(g["changed"]) == 1
    assert g["changed"][0].startswith("the executable's contents at the same version (sha256 ")


def test_a_version_change_names_both_versions(claude_gated, monkeypatch):
    pass_isolation(claude_gated, participant="claude")
    monkeypatch.setattr(isolation.peers, "cli_version", lambda *a, **k: "9.9.9 (Claude Code)")
    g = gate(claude_gated)
    assert [c for c in g["changed"] if "version" in c] == [g["changed"][0]]
    assert g["changed"][0].endswith("-> 9.9.9 (Claude Code))")


def test_the_nearest_passing_check_is_compared(claude_gated):
    """A passing check of another configuration (web search off) isn't named as the cause."""
    pass_isolation(claude_gated, participant="claude")
    settings(claude_gated, permissions={"allow": ["Read"]})
    conf = cfg.Config.load()
    desc = isolation.describe(claude_gated["bus"], adapter("claude", conf), "read-only", "/", "/")[0]
    other = {**desc, "web_search": not desc["web_search"], "args": "other"}  # newer, but two parts off
    claude_gated["bus"].add_isolation_check(isolation.fingerprint(other), "claude", "read-only", "pass", "pass",
                                            other, [["OK", "turn:fresh", ""]])
    assert gate(claude_gated)["changed"] == ["Claude Code's user settings: permissions"]


def test_an_earlier_descriptor_format_is_named_as_such(claude_gated):
    pass_isolation(claude_gated, participant="claude")
    conf = cfg.Config.load()
    desc = isolation.describe(claude_gated["bus"], adapter("claude", conf), "read-only", "/", "/")[0]
    old = {**desc, "check": "2", "claude_settings": "abc", "plugins": [["p@m", "1", "sha", None, None, None]]}
    old.pop(isolation.ABOUT)
    assert isolation._changed(old, desc) == [
        "the live check's revision (2 -> 3)", "Claude Code's user settings (recorded differently by the earlier check)",
        "the Claude Code plugins (recorded differently by the earlier check)"]


def test_codex_changes_are_named_too():
    old = {"mcp_servers": [["a", ["user"]]], "sandbox_launcher": {"bwrap": "/b", "sha256": "1", "broker": "x"},
           "commands_path": {"guard": "/g", "review_path": ["/r1"]}, "web_search": True}
    new = {"mcp_servers": [["b", ["user"]]], "sandbox_launcher": {"bwrap": "/b", "sha256": "2", "broker": "y"},
           "commands_path": {"guard": "/g", "review_path": ["/r2"]}, "web_search": False}
    assert isolation._changed(old, new) == [
        "the commands' review_path (+/r2, -/r1)", "the configured MCP servers (+b, -a)",
        "agent-bus's broker code (broker.py, procinfo.py, snapshot.py)", "the sandbox's bwrap's contents (/b)",
        "web search (true -> false)"]


def test_the_about_part_never_counts():
    assert isolation.fingerprint({"a": 1}) == isolation.fingerprint({"a": 1, isolation.ABOUT: {"x": 2}})


# ------------------------------------------------------------- a turn's own plugin list

def plugin(source, path):
    return {"name": source.split("@")[0], "path": path, "source": source}


@pytest.mark.parametrize("listed, why", [
    ([plugin("cc-plugin-verbs@builtin", "builtin")], None),
    ([plugin("s@synced", "/synced/s"), plugin("k@skills-dir", "/home/.claude/skills")], None),
    ([plugin("x@synced", "builtin")], "plugin(s) agent-bus's fingerprint didn't take in: x@synced"),
    ([plugin("p@m", "/roots/p")], None),
    ([plugin("p@m", "/roots/p/../p")], None),
    ([plugin("x@inline", "/x")], "plugin(s) agent-bus's fingerprint didn't take in: x@inline"),
    ([plugin("evil@builtin", "/x")], "plugin(s) agent-bus's fingerprint didn't take in: evil@builtin"),
    ([plugin("p@m", "/elsewhere")], "plugin(s) loaded from another folder than the one fingerprinted: p@m"),
    ("nope", "no readable plugin list"),
    (None, "no readable plugin list")])
def test_a_turns_plugin_list_must_match_its_fingerprint(env, listed, why):
    ad = adapter("claude", cfg.Config.load())
    ad.init_plugins = {"p@m": {os.path.realpath("/roots/p")}}
    assert ad.init_problem(init(plugins=listed)) == why
    ad.init_plugins = None  # not set: not checked
    assert ad.init_problem(init(plugins=listed)) is None


def test_plugin_roots_come_from_the_about_part():
    desc = {"harness": "claude", isolation.ABOUT: {"plugins": [{"id": "p@m", "root": "/a", "version": "1"},
                                                              {"id": "p@m", "root": "/b", "version": "1"}]}}
    assert isolation.plugin_roots(desc) == {"p@m": {"/a", "/b"}}
    assert isolation.plugin_roots({"harness": "codex"}) is None


def test_a_turn_loading_a_plugin_its_gate_didnt_take_in_is_failed(claude_gated, monkeypatch):
    root = install(claude_gated, files={"agents/a.md": "one"})
    pass_isolation(claude_gated, participant="claude")
    ok = [plugin("p@m", str(root)), plugin("cc-plugin-verbs@builtin", "builtin")]
    monkeypatch.setenv("FAKE_CLAUDE_INIT", json.dumps({"plugins": ok}))
    tid = discussion(claude_gated)
    ends, notices, posted = outcome(claude_gated, tid)
    assert posted and not notices
    monkeypatch.setenv("FAKE_CLAUDE_INIT", json.dumps({"plugins": [*ok, plugin("other@m", "/s")]}))
    tid = discussion(claude_gated)
    ends, notices, posted = outcome(claude_gated, tid)
    assert not posted and notices and "fingerprint didn't take in: other@m" in notices[0]
