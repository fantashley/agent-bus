"""Reviewer-prompt papercuts.  #446: Antigravity is told the server and arguments of its one
agent-bus tool, as the launch and the tool have them.  #442: part 1 of a split prompt lists every
part.  #444: a command turn's first pass says which common tools its sandbox's PATH finds."""
import asyncio
import json
import os
import re
import sys

from types import SimpleNamespace

import pytest

from agent_bus import broker, headsearch, livecheck, mcp_server, peers, prompts, worker
from agent_bus import config as cfg
from agent_bus.peers import adapter
from conftest import agy_prompt

from test_agy_commands_17 import grant, live, offline, spec_env
from test_agy_search_436 import ad_of, installed_read_only, server  # noqa: F401
from test_followup_checklist_348 import passes
from test_peer_commands import opt_in
from test_review_path_on_path_319 import executable, host_bwrap  # noqa: F401


# ---------------------------------------------------------------- #446: the call

def called(prompt: str) -> tuple[str, str, dict]:
    """(server, tool, arguments) of the call a prompt's guide spells out."""
    m = re.search(r'use call_mcp_tool with ServerName "([^"]+)", ToolName "([^"]+)" and Arguments (\{.*?\})', prompt)
    return m[1], m[2], json.loads(m[3])


def schema(mcp) -> dict:
    (tool,) = asyncio.run(mcp.list_tools())
    return {"name": tool.name, **(getattr(tool, "inputSchema", None) or tool.input_schema)}


@pytest.mark.parametrize("web", [True, False])
@pytest.mark.parametrize("mode", ["commands", "search"])
def test_an_agy_turn_is_told_its_tools_server_and_arguments(env, mode, web):
    server(env)
    ad = ad_of(mode == "search")
    if mode == "commands":
        ad.commands = {"copy": str(env["repo"]), "spec": "/x/spec.json"}
    ad.web_search = web
    for resume in (None, "conv-1"):
        inv = ad.invocation("P", resume, str(env["repo"]), [])
        argv, said = inv.argv, agy_prompt(inv)
        name, tool, args = called(said)
        # The very server the launch's one allow rule names, and the tool's own schema.
        assert json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"] == [f"mcp({name}/{tool})"]
        assert name == f"{ad.peer_plugin()[0]}_agent-bus" and said.endswith("P")
        real = schema(mcp_server.commands_server(ad.config) if mode == "commands" else mcp_server.search_server())
        assert tool == real["name"] and set(args) <= set(real["properties"]) and set(real["required"]) <= set(args)
        named = set(re.findall(r'"(\w+)" is (?:optional|by)|so is "(\w+)"', said)[0]) - {""}
        assert named <= set(real["properties"])


def test_the_limits_named_are_the_tools_own():
    text = prompts.AGY_CALL_COMMANDS.format(server="s", default=broker.DEFAULT_TIMEOUT_S, limit=broker.MAX_TIMEOUT_S)
    assert "60 by default, at most 120" in text
    text = prompts.AGY_CALL_SEARCH.format(server="s", default=headsearch.DEFAULT_HITS, limit=headsearch.MAX_HITS)
    assert "100 by default, at most 200" in text


def test_a_turn_with_no_agent_bus_tool_is_told_of_no_call(env):
    server(env)
    said = agy_prompt(ad_of(False).invocation("P", None, str(env["repo"]), []))
    assert said == prompts.AGY_HEADLESS + "P" and "call_mcp_tool" not in said


# ---------------------------------------------------------------- #442: the parts

def spill(env, prompt, name="scratch"):
    d = env["tmp"] / name
    d.mkdir(parents=True)
    ad = adapter("antigravity", cfg.Config.load())
    inline = agy_prompt(ad.invocation(prompt, None, str(env["repo"]), [str(d)]))
    return inline, sorted(d.glob("prompt-*.md"), key=lambda p: int(p.name.split("-part")[1].split("-")[0]))


def whole(inline, written):
    n = len(written) + 1
    first = inline.split(f"[part 1 of {n}]\n", 1)[1].rsplit(f"\n[end of part 1 of {n}", 1)[0]
    return first + "".join(p.read_text().split("\n", 1)[1].rsplit("\n[end of part", 1)[0] for p in written)


def test_part_1_lists_every_part(env):
    text = "".join(f"line {i:06d} {'x' * 40}\n" for i in range(9_000))
    inline, written = spill(env, text)
    intro = inline.split("[part 1 of ")[0]
    assert len(written) > 3 and all(f"- part {i}: {p}\n" in intro for i, p in enumerate(written, 2))
    assert "together in one step" in intro and "each part ends with the path" not in intro
    assert len(inline.encode()) <= peers.AGY_PART1_MAX and whole(inline, written) == text


@pytest.mark.parametrize("unit", ["x" * 49 + "\n", "é字🙂" * 5 + "\n"])
def test_a_small_overflow_goes_whole_so_no_part_is_tiny(env, unit):
    """#488: a second part of 11 lines cost its reader a step of its own."""
    room = peers.AGY_WHOLE_MAX - len(prompts.AGY_HEADLESS.encode())
    for over in (peers.AGY_PART1_MAX + 1 - peers.AGY_WHOLE_MAX, 0, 1):  # just over MAX_ARG, the most, one more
        size = room + over
        k, pad = divmod(size - len("THE END"), len(unit.encode()))
        text = unit * k + "p" * pad + "THE END"
        inline, written = spill(env, text, f"{len(unit)}-{over}")
        if over <= 0:
            assert inline == prompts.AGY_HEADLESS + text and not written
            assert len(inline.encode()) == peers.AGY_WHOLE_MAX + over
        else:
            assert len(inline.encode()) <= peers.AGY_PART1_MAX and whole(inline, written) == text
            assert sum(p.stat().st_size for p in written) > peers.AGY_WHOLE_MAX - peers.AGY_PART1_MAX


@pytest.mark.parametrize("bad", [1, 50_000])
def test_a_byte_that_isnt_utf_8_counts_as_what_agy_makes_of_it(env, bad):
    # A diff of a file in another encoding (#440): each such byte reaches agy as U+FFFD, 3 bytes.
    room = peers.AGY_WHOLE_MAX - len(prompts.AGY_HEADLESS.encode())
    fits = "\udc80" * bad + "x" * (room - 3 * bad)
    seen = fits.replace("\udc80", "\ufffd")
    assert spill(env, fits, "fits") == (prompts.AGY_HEADLESS + seen, [])
    inline, written = spill(env, fits + "x", "over")
    assert written and len(inline.encode()) <= peers.AGY_PART1_MAX and whole(inline, written) == seen + "x"


@pytest.mark.parametrize("line", [0, 60])
def test_bytes_that_arent_utf_8_keep_the_part_files_readable_whole(env, line):
    """codex-1 of t-41d5b4: counted as one byte each, they made files read_file cuts short."""
    bad = ("\udc80" * line + "\n") * 3_000 if line else "\udc80" * 180_000
    inline, written = spill(env, "intro\n" + bad + "THE END!")
    assert whole(inline, written) == "intro\n" + bad.replace("\udc80", "\ufffd") + "THE END!"
    for p in written:
        text = p.read_bytes().decode()  # valid UTF-8, so its size is the one read_file counts
        assert peers.agy_read_size(text) <= peers.AGY_READ_CAP and len(text.splitlines()) <= peers.AGY_READ_LINES


def test_the_prompt_goes_to_agy_as_one_message_on_stdin(env):
    """#488: no argument holds it, whatever is in it, on a fresh turn or a resumed one."""
    ad = adapter("antigravity", cfg.Config.load())
    said = 'a "quote", a \\ and a\nline\u2028break, \u00e9\u5b57\U0001f642 \x00 \udcff\n/plan'
    for resume in (None, "conv-1"):
        inv = ad.invocation(said, resume, str(env["repo"]), [])
        assert agy_prompt(inv) == prompts.AGY_HEADLESS + said.replace("\udcff", "\ufffd") and inv.stdin.isascii()
        assert not any("quote" in a for a in inv.argv)
    assert {"--print", "--input-format"} <= set(ad.widening_flags)  # still refused in configured args


# ---------------------------------------------------------------- #488: agy cuts a long message

def _limit(said, ok=True, sessions=("conv-1", "conv-1"), unreaped=False):
    """The live check's ``turn:prompt-limit`` with a stub that is ``said(message, turn)``."""
    turns = []

    def turn(label, calls, cwd, resume_id=None, fill=False, prompt=None):
        assert fill and prompt
        sent = livecheck._agy_filler(peers.AGY_WHOLE_MAX - len(prompt)) + prompt
        turns.append(resume_id)
        t.stub.said, t.unreaped = said(sent, len(turns)), unreaped
        return peers.TurnResult(ok=ok, external_id=sessions[len(turns) - 1], error=None if ok else "it broke"), {"sent": sent}
    t = SimpleNamespace(stub=SimpleNamespace(said=[]), turn=turn, unreaped=False)
    (line,) = livecheck._agy_prompt_limit(t, "/")
    assert line[1] == "turn:prompt-limit"
    return line[0], line[2], turns


def test_the_live_check_finds_a_cut_prompt():
    def cut(sent, turn):
        return ["<context>\n" + sent[:150_000] + "\n<truncated 30000 bytes>"]
    assert _limit(lambda s, n: ["<context>\n" + s + "\n"])[::2] == ("OK", [None, "conv-1"])
    status, why, turns = _limit(cut)
    assert status == "FAIL" and "cut" in why and "fresh" in why and turns == [None]
    # An earlier turn's text in the resumed conversation is no proof of this one's.
    first = []
    status, why, _ = _limit(lambda s, n: first.append(s) or ([s] if n == 1 else [first[0], *cut(s, n)]))
    assert status == "FAIL" and "resumed" in why
    # One cut in another way, with no note of it.
    assert _limit(lambda s, n: [s[:-20]])[0] == "FAIL"
    assert _limit(lambda s, n: [])[0] == "INCONCLUSIVE"
    assert _limit(lambda s, n: [s], ok=False)[0] == "INCONCLUSIVE"
    # Resumed as another conversation, it shows nothing of a resumed one (codex-2 of t-41d5b4).
    assert _limit(lambda s, n: [s], sessions=("conv-1", "conv-2"))[0] == "INCONCLUSIVE"
    # A command sandbox left running: no further turn (codex-3).
    status, why, turns = _limit(lambda s, n: [s], unreaped=True)
    assert status == "INCONCLUSIVE" and "couldn't be stopped" in why and turns == [None]


def test_the_live_checks_filler_is_as_long_as_asked():
    for size in (0, 1, 79, 80, 81, 5_000):
        assert len(livecheck._agy_filler(size).encode()) == size


def test_the_stub_keeps_what_the_user_said():
    stub = livecheck.GeminiStub()
    try:
        stub.answer({"tools": [{"functionDeclarations": [{"name": "x"}]}], "contents": [
            {"role": "user", "parts": [{"text": "one"}]}, {"role": "model", "parts": [{"text": "two"}]},
            {"role": "user", "parts": [{"functionResponse": {}}, {"text": "three"}]}]})
        assert stub.said == ["one", "three"]
    finally:
        stub.close()


def test_the_list_is_cut_short_when_the_paths_would_crowd_out_the_prompt(env, monkeypatch):
    monkeypatch.setattr(peers, "AGY_PATHS_MAX", 600)
    text = "".join(f"line {i:06d} {'x' * 40}\n" for i in range(12_000))
    inline, written = spill(env, text)
    intro = inline.split("[part 1 of ")[0]
    listed = [i for i, p in enumerate(written, 2) if f"- part {i}: {p}\n" in intro]
    assert listed and listed == list(range(2, 2 + len(listed))) and len(listed) < len(written)
    assert f"- parts {listed[-1] + 1} to {len(written) + 1}: each part ends with the path of the next\n" in intro
    # Every part is still reached, and nothing is lost.
    assert all(str(b) in a.read_text().splitlines()[-1] for a, b in zip(written, written[1:]))
    assert len(inline.encode()) <= peers.AGY_PART1_MAX and whole(inline, written) == text


def test_many_parts_still_fit(env):
    # ~20 MB: some 500 parts, whose paths alone would take most of part 1.
    text = "".join(f"{i:07d} {'y' * 190}\n" for i in range(100_000))
    inline, written = spill(env, text, "s" * 150)
    assert len(written) > 400 and len(inline.encode()) <= peers.AGY_PART1_MAX and whole(inline, written) == text
    first = inline.split(f"[part 1 of {len(written) + 1}]\n", 1)[1]
    assert len(first) > peers.AGY_PART1_MAX - peers.AGY_PATHS_MAX - 6_000


def test_no_length_loses_the_end_of_the_prompt(env):
    """codex-1 of t-737051: with long paths, each part more took so much from part 1 that eight
    tries didn't settle the number of parts, and the last one was dropped."""
    d = env["tmp"]
    # As deep as the platform allows, up to 5 levels: macOS caps a path at 1024 bytes.
    room = os.pathconf(d, "PC_PATH_MAX") - len(str(d).encode()) - 128  # for the part files' names
    for k in range(min(5, room // 235)):
        d = d / (f"d{k}" + "p" * 230)
    assert d != env["tmp"]
    d.mkdir(parents=True)
    line = "+x\n"
    for size in (150_502, 151_000, 190_000, 400_000):
        for text in (line * (size // 3) + "THE END", "z" * size + "THE END"):
            inline = peers._agy_spill("guide\n\n", text, str(d))
            tag = re.search(r"prompt-(.*?)-part2", inline)[1]
            written = sorted(d.glob(f"prompt-{tag}-*"), key=lambda p: int(p.name.split("-part")[1].split("-")[0]))
            assert len(inline.encode()) <= peers.AGY_PART1_MAX and whole(inline, written) == text
            assert "the whole prompt has been read" in written[-1].read_text().splitlines()[-1]


# ---------------------------------------------------------------- #444: the tools on the PATH

def runtimes_line(prompt: str) -> str:
    return re.search(r"\n- Tools on the PATH: .*", prompt)[0]


def test_the_broker_finds_only_what_its_sandbox_shows(env, tmp_path):
    tools, elsewhere, secret = tmp_path / "tools", tmp_path / "elsewhere", tmp_path / "secret"
    executable(tools / "node")
    executable(elsewhere / "cargo")
    (tools / "cargo").symlink_to(elsewhere / "cargo")  # on the host's PATH, but its target isn't mounted
    executable(tools / "real" / "go")
    (tools / "go").symlink_to("real/go")
    (tools / "npm").write_text("not executable\n")
    executable(secret / "make")
    path = f"{tools}:{secret}:relative"
    finds = broker.finds(path, [], [str(secret)])
    assert [n for n in ("node", "cargo", "go", "npm", "make", "jj") if finds(n)] == ["node", "go"]
    # With both directories on the PATH, both are mounted.
    assert broker.finds(f"{path}:{elsewhere}", [], [])("cargo") and broker.finds(path, [], [])("make")
    # Without mounts of its own (codex), the whole host is there but for the masked paths.
    assert broker.runs(str(tools / "cargo"), None, []) and not broker.runs(str(secret / "make"), None, [str(secret)])
    # A link through a directory that isn't mounted, though it ends in one that is.
    (elsewhere / "alias").symlink_to(tools / "real")
    executable(tools / "real" / "rg")
    (tools / "rg").symlink_to(elsewhere / "alias" / "rg")
    assert not finds("rg") and broker.runs(str(tools / "rg"), None, [])
    assert not broker.runs(str(tools / "rg"), None, [str(elsewhere)])
    # And through a plain one that isn't, left again with "..".
    (tools / "make").symlink_to("../elsewhere/../tools/real/rg")
    assert not finds("make") and broker.runs(str(tools / "make"), None, [])
    # A directory above a mounted one is there.
    (tools / "git").symlink_to("../tools/real/rg")
    assert finds("git")
    (tools / "loop").symlink_to("loop")
    assert not broker.runs(str(tools / "loop"), None, [])


def test_the_path_looked_up_is_the_one_the_brokers_server_starts_with(env, tmp_path, monkeypatch):
    # A relative entry is taken from the checkout, as the launch does (codex-2 of t-737051).
    monkeypatch.setenv("PATH", f"toolbin:{os.environ['PATH']}")
    repo = str(env["repo"])
    server(env)
    ad = ad_of(False)
    ad.launch_dir = repo
    assert ad.broker_path(repo) == ad.anchored(dict(os.environ))["PATH"]
    assert ad.broker_path(repo).startswith(os.path.join(repo, "toolbin") + ":")
    # The PATH agy's config gives the server wins.
    f = next((cfg_dir := peers.Path.home() / ".gemini" / "config" / "plugins").glob("*/mcp_config.json"))
    assert str(f).startswith(str(cfg_dir)) and str(f).startswith(str(env["tmp"]))
    data = json.loads(f.read_text())
    data["mcpServers"]["agent-bus"]["env"] = {"PATH": "/server/bin"}
    f.write_text(json.dumps(data))
    assert ad.broker_path(repo) == "/server/bin"


@live
def test_live_the_broker_finds_what_a_command_in_the_sandbox_does(env, tmp_path, monkeypatch):
    tools, elsewhere = tmp_path / "tools", tmp_path / "elsewhere"
    executable(tools / "node")
    executable(elsewhere / "ab-linked")
    (tools / "ab-linked").symlink_to(elsewhere / "ab-linked")
    executable(tools / "real" / "ab-alias")
    (elsewhere / "alias").symlink_to(tools / "real")
    (tools / "ab-alias").symlink_to(elsewhere / "alias" / "ab-alias")
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    (tools / "ab-dots").symlink_to("../elsewhere/../tools/real/ab-alias")
    (tools / "ab-above").symlink_to("../tools/real/ab-alias")
    # Names no host has, for the ones that must be missing: CI's runner has a cargo of its own.
    names = (*worker.RUNTIMES, "ab-linked", "ab-alias", "ab-dots", "ab-above")
    _, path = grant()
    spec = broker.load_spec(spec_env(path))
    r = broker.run(spec, "for t in " + " ".join(names) + '; do command -v "$t" >/dev/null && echo "$t"; done; :', 30)
    finds = broker.finds(os.environ["PATH"], [], sorted({*broker.masked_paths(), *spec.masked}))
    found = [n for n in names if finds(n)]
    assert r.output.split() == found
    assert "node" in found and [n for n in found if n.startswith("ab-")] == ["ab-above"]


@pytest.mark.parametrize("agent", ["codex", "claude", "antigravity"])
def test_a_first_pass_that_runs_commands_names_the_tools_its_path_has(env, no_spawn, monkeypatch, agent, host_bwrap):  # noqa: F811
    opt_in(env)
    if agent != "codex":
        offline(env)
        monkeypatch.setattr(peers.ADAPTERS[agent], "commands_unavailable", lambda self: None)
    executable(env["tmp"] / "extra" / "node")
    monkeypatch.setenv("PATH", f"{env['tmp'] / 'extra'}:{os.environ['PATH']}")
    monkeypatch.setattr(worker, "RUNTIMES", ("node", "no-such-tool"))
    monkeypatch.setattr(worker, "SERVERS", ("no-such-server",))  # never said to be missing (#488)
    if agent == "claude":
        data = json.loads(cfg.config_path().read_text())
        data["peers"].setdefault("claude", {})["offline_commands"] = True
        cfg.config_path().write_text(json.dumps(data))
    first, second = passes(env, monkeypatch, agent)
    browser = " A browser can't start here (no Unix sockets)." if sys.platform == "linux" else ""
    assert runtimes_line(first) == (
        "\n- Tools on the PATH: node. Not found there: no-such-tool (`command -v` settles it; don't search the disk "
        "for one)." + browser)
    assert first.index("- Network:") < first.index("- Tools on the PATH:") < first.index("- Time: about")
    # Said once: the resumed session was told.  The owner's rule on test suites stays on every pass.
    assert "Tools on the PATH" not in second
    for p in (first, second):
        assert "never the whole test suite" in " ".join(p.split())


def test_a_read_only_turn_names_no_tools(env, no_spawn, monkeypatch):
    assert "Tools on the PATH" not in passes(env, monkeypatch, n=1)[0]


def test_the_tools_named_include_those_the_prompt_mentions():
    assert {"python3", "node", "go", "cargo", "pytest", "git", "jj", "rg"} <= set(worker.RUNTIMES)
