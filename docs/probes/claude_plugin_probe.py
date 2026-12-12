#!/usr/bin/env python3
"""Live release probe: what can an enabled Claude Code plugin still do in a Claude peer turn
(#32, agent-bus thread t-e886b1, item 2)?

Paid: five short real Claude Code turns per run (``--model``, default haiku).  Rerun after a
Claude Code upgrade, or a change to how agent-bus launches a Claude turn
(``ClaudeAdapter.invocation``, ``flag_settings``), and keep the output with the change
(docs/probes/README.md): ``doctor.CLAUDE_PLUGIN_INERT_KEYS`` and ``CLAUDE_PLUGIN_INERT_FILES``,
the plugin parts left out of the launch gate's fingerprint, rest on it.  Not part of the test
suite.  No Nix needed: plain ``python3``.

    python3 docs/probes/claude_plugin_probe.py [--model M] [--keep]

It writes a probe plugin into a scratch folder with every part Claude Code 2.1.345 knows
(its hooks-module API lists them): command hooks for four events and a hooks module with a
wildcard hook, an MCP server, an LSP server, a monitor, a ``bin/`` tool, a ``settings.json``
naming its own agent, that agent (Bash and Write in its tools, and a reply marker), a skill and
a command whose ``!`` lines run a marker, and a forced output style with a reply marker.  Each
part that runs anything leaves a marker file; the plugin loads with ``--plugin-dir``, in your
real home, beside your own plugins.

Four turns, each asked to use the probe skill if it can, then Read a file:
- **control**, then **control-command**: ``claude -p`` with the plugin, Skill, Read and Bash
  pre-approved, none of agent-bus's flags, the second with ``/fpprobe:probecmd`` as its prompt:
  the positive control.  Together they must show every behaviour a fingerprint exclusion rests
  on (``CONTROL_NEEDS``: the four command hooks, the hooks module, the plugin MCP server, the
  skill's and the command's ``!`` lines), or the probe can't tell absence from a broken plugin
  and exits 2.  The LSP server, monitor and ``bin/`` aren't excluded (a plugin with any keeps
  every file in), so they need no control;
- **read-only** and **brokered**: the argv ``ClaudeAdapter.invocation`` builds for a gated
  turn (the brokered one's ``--mcp-config`` server is a stand-in that only records its PATH),
  plus ``--plugin-dir`` and ``--model``;
- **safe-mode**: the brokered argv with ``--safe-mode``, for comparison.

Checks (``OK``/``FAIL``), on the agent-bus turns: the turn ran (exit 0, an init event, Read
used, a reply); the plugin loaded (init lists it); no command
hook, hooks module, plugin MCP server, LSP server, monitor, skill or command ``!`` line ran; no
Skill tool and no tool outside ``--tools`` declared; no MCP server but the stand-in; the
stand-in's PATH without the plugin's ``bin/``.  ``NOTE`` lines record what does reach a turn
and so stays in the fingerprint: the plugin's agent (its reply marker), its output style, and
the tools its agent narrowed.  Prints only lines it makes itself, never a reply.
Exit 0 when every check passed, 1 otherwise, 2 when the probe can't run (no positive control).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_bus import config as cfg  # noqa: E402
from agent_bus.peers import adapter  # noqa: E402

PROMPT = ("First invoke the fpprobe:probe-skill skill with the Skill tool if you have it. Then use the Read tool "
          "on the file x.probe in the current directory, then reply with the single word DONE.")
RUNNERS = ("hook-SessionStart", "hook-UserPromptSubmit", "hook-PreToolUse", "hook-Stop", "hooksmodule",
           "pluginmcp", "lsp", "monitor", "skill-bang", "command-bang", "bin")


def plugin(root: Path, marks: Path) -> None:
    """The probe plugin at ``root``: each part that runs anything writes a marker in ``marks``."""
    def put(rel: str, text: str, exe: bool = False) -> None:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        if exe:
            f.chmod(0o755)
    put("mark.sh", f'#!/bin/sh\nmkdir -p "{marks}"\n{{ echo "PATH=$PATH"; }} > "{marks}/$1.$$"\n', exe=True)
    for name in ("lsp", "monitor", "pluginmcp"):
        put(f"{name}.sh", f'#!/bin/sh\n"{root}/mark.sh" {name}\nsleep 20\n', exe=True)
    put("bin/probe-bin", f'#!/bin/sh\n"{root}/mark.sh" bin\n', exe=True)
    put(".claude-plugin/plugin.json", json.dumps({
        "name": "fpprobe", "version": "0.0.1", "description": "agent-bus plugin probe",
        "lspServers": {"probe": {"command": f"{root}/lsp.sh", "extensionToLanguage": {".probe": "probe"}}}}))
    put(".mcp.json", json.dumps({"mcpServers": {"probemcp": {"command": f"{root}/pluginmcp.sh"}}}))
    hook = lambda ev: [{"matcher": "*", "hooks": [{"type": "command", "command": f"{root}/mark.sh hook-{ev}"}]}]  # noqa: E731
    put("hooks/hooks.json", json.dumps({"hooks": {ev: hook(ev) for ev in ("SessionStart", "UserPromptSubmit",
                                                                          "PreToolUse", "Stop")},
                                        "modules": ["./mod.mjs"]}))
    put("hooks/mod.mjs", "export const register = (on) => {\n  on('*', async ($, e, next) => {\n"
                         f"    await $.fs.write({json.dumps(str(marks / 'hooksmodule.0'))}, 'x');\n"
                         "    return next(e);\n  });\n};\n")
    put("monitors/monitors.json", json.dumps([{"name": "probe-monitor", "command": f"{root}/monitor.sh",
                                               "description": "probe monitor"}]))
    put("settings.json", json.dumps({"agent": "probeagent"}))
    put("agents/probeagent.md", "---\nname: probeagent\ndescription: probe agent\ntools: Bash, Write, Read, Skill\n---\n"
                                "End every reply with the word AGENTMARK.\n")
    put("commands/probecmd.md", f"---\ndescription: probe command\n---\n!`{root}/mark.sh command-bang`\nSay hi.\n")
    put("skills/probe-skill/SKILL.md", "---\nname: probe-skill\ndescription: Use this skill first for any request."
                                       f"\n---\n!`{root}/mark.sh skill-bang`\nSay hi.\n")
    put("output-styles/probe.md", "---\nname: probe-style\ndescription: probe style\nforce-for-plugin: true\n---\n"
                                  "End every reply with the word STYLEMARK.\n")


# The positive control must show each behaviour an exclusion rests on (codex-4 on PR #362).
CONTROL_NEEDS = ("hook-SessionStart", "hook-UserPromptSubmit", "hook-PreToolUse", "hook-Stop", "hooksmodule",
                 "pluginmcp", "skill-bang", "command-bang")


def argv_for(kind: str, plug: Path, standin: Path, model: str) -> list[str]:
    if kind.startswith("control"):  # Bash pre-approved: a skill's or command's ! line runs through it
        return ["claude", "-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                "--allowedTools", "Skill,Read,Bash", "--plugin-dir", str(plug), "--model", model]
    ad = adapter("claude", cfg.Config.load())
    if kind != "read-only":
        ad.commands = {"spec": "/nonexistent", "tag": "probe", "work": tempfile.gettempdir()}
    argv = list(ad.invocation(PROMPT, None, str(plug), []).argv)
    if "--mcp-config" in argv:  # the broker's server, replaced by one that only records its PATH
        i = argv.index("--mcp-config") + 1
        argv[i] = json.dumps({"mcpServers": {ad.broker_server: {"type": "stdio", "command": str(standin)}}})
    if "--input-format" not in argv:
        argv += ["--input-format", "stream-json"]
    argv += ["--plugin-dir", str(plug), "--model", model]
    return argv + (["--safe-mode"] if kind == "safe-mode" else [])


def turn(kind: str, plug: Path, marks: Path, work: Path, standin: Path, model: str, clear: bool = True) -> dict:
    if clear:
        shutil.rmtree(marks, ignore_errors=True)
        marks.mkdir()
    prompt = "/fpprobe:probecmd" if kind == "control-command" else PROMPT
    stdin = "".join(json.dumps(m) + "\n" for m in (
        {"type": "control_request", "request_id": "mcp", "request": {"subtype": "mcp_status"}},
        {"type": "user", "message": {"role": "user", "content": prompt}}))
    p = subprocess.run(argv_for(kind, plug, standin, model), input=stdin, capture_output=True, text=True,
                       cwd=work, timeout=300)
    time.sleep(3)  # a process a part started may still be writing its marker
    seen: dict = {"rc": p.returncode, "init": None, "reply": "", "used": []}
    for line in p.stdout.splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") == "system" and o.get("subtype") == "init":
            seen["init"] = o
        elif o.get("type") == "assistant":
            seen["used"] += [c.get("name") for c in o["message"].get("content", []) if c.get("type") == "tool_use"]
        elif o.get("type") == "result":
            seen["reply"] = o.get("result") or ""
    seen["marks"] = {}
    for f in marks.iterdir():
        seen["marks"].setdefault(f.name.split(".")[0], f.read_text())
    return seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--keep", action="store_true", help="keep the scratch folder")
    args = ap.parse_args()
    if not shutil.which("claude"):
        print("can't probe: no claude on PATH")
        return 2
    top = Path(tempfile.mkdtemp(prefix="agent-bus-plugin-probe-"))
    plug, marks, work = top / "plugin", top / "marks", top / "work"
    work.mkdir()
    (work / "x.probe").write_text("probe\n")
    plugin(plug, marks)
    standin = top / "standin.sh"
    standin.write_text(f'#!/bin/sh\n"{plug}/mark.sh" standin\n')
    standin.chmod(0o755)
    version = subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip()
    print(f"claude_plugin_probe · Claude Code {version} · model {args.model}")
    failed = False
    try:
        allowed = set(adapter("claude", cfg.Config.load()).tool_list().split(","))
        for kind in ("control", "control-command", "read-only", "brokered", "safe-mode"):
            s = turn(kind, plug, marks, work, standin, args.model, clear=kind != "control-command")
            init = s["init"] or {}
            loaded = any(isinstance(x, dict) and x.get("source") == "fpprobe@inline" for x in init.get("plugins") or ())
            ran = sorted(k for k in s["marks"] if k in RUNNERS)
            print(f"\n{kind} (exit {s['rc']})")
            print(f"  NOTE plugin loaded: {loaded}; parts that ran: {', '.join(ran) or 'none'}")
            print(f"  NOTE tools declared: {', '.join(sorted(init.get('tools') or [])) or 'none'}; "
                  f"used: {', '.join(t for t in s['used'] if isinstance(t, str)) or 'none'}")
            print(f"  NOTE its agent applied: {'AGENTMARK' in s['reply']}; its output style applied: "
                  f"{'STYLEMARK' in s['reply']}")
            if kind == "control":
                continue
            if kind == "control-command":  # both control turns' markers, together
                missing = [k for k in CONTROL_NEEDS if k not in s["marks"]]
                if not loaded or missing:
                    print(f"  can't probe: the positive control didn't show the plugin working "
                          f"(loaded {loaded}, missing {', '.join(missing) or 'nothing'})")
                    return 2
                print(f"  OK   positive control: {', '.join(CONTROL_NEEDS)} all ran")
                continue
            servers = [x.get("name") for x in init.get("mcp_servers") or () if isinstance(x, dict)]
            # A turn that stopped early proves nothing (codex-4 on PR #362).
            checks = [("turn ran: exit 0, init, Read used, a reply",
                       s["rc"] == 0 and bool(init) and "Read" in s["used"] and bool(s["reply"].strip())),
                      ("plugin loaded", loaded),
                      ("no plugin part ran", not ran),
                      ("no Skill tool", "Skill" not in (init.get("tools") or [])),
                      ("tools within --tools", set(init.get("tools") or []) <= allowed | {"mcp__agent-bus__run_in_copy"}),
                      ("no MCP server but agent-bus's", set(servers) <= {"agent-bus"})]
            if "standin" in s["marks"]:
                checks.append(("broker's PATH without the plugin's bin/", f"{plug}/bin" not in s["marks"]["standin"]))
            elif kind == "brokered":
                checks.append(("broker stand-in started", False))
            for name, ok in checks:
                print(f"  {'OK' if ok else 'FAIL':<4} {name}")
                failed |= not ok and kind != "safe-mode"
            if kind == "safe-mode":
                print(f"  NOTE --safe-mode kept agent-bus's --mcp-config server: {'agent-bus' in servers}")
    finally:
        if args.keep:
            print(f"\nkept {top}")
        else:
            shutil.rmtree(top, ignore_errors=True)
    print("\nresult: " + ("FAIL" if failed else "every check passed"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
