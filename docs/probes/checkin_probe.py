#!/usr/bin/env python3
"""Live probe: can a peer CLI take a check-in message in the middle of a turn (#292)?

Paid: each run is one short model turn (two for ``resume``).  Rerun after a CLI upgrade and
compare with docs/mid-turn-check-ins.md.  Not part of the test suite.

    python3 docs/probes/checkin_probe.py <cli> <mode> [--model M] [--keep]

    cli   claude | codex | agy
    mode  steer      send the check-in while the turn runs, on the channel the CLI offers
                     (claude: stream-json stdin; codex: app-server turn/steer; agy: stream-json stdin)
          queue      codex only: `codex queue` against a running `codex exec`
          interrupt  claude only: a stream-json control_request interrupt, then the check-in, same process
          resume     stop the CLI (SIGTERM to its process group) after the second file read, then
                     resume the session with the check-in in a new process

The task: read six files one at a time (each holds a random word), then reply with the words.
The check-in goes in after the second read and asks for a "Progress:" line and a CHECKIN-SEEN
marker at the end of the reply.  The summary printed at the end says whether the check-in reached
the model before the turn ended (a Progress line, or the next tool call, after it), whether the
reply has every word (the session kept its context) and the marker, and how long each part took.

Everything runs in a new scratch directory (removed unless --keep): read-only tools, and
AGENT_BUS_PEER=1 so an agent-bus MCP server refuses every tool.  MCP servers: none for claude
(--strict-mcp-config); codex's are all switched off (`codex mcp list`, as agent-bus does); agy
has no switch, so the probe refuses to run while one other than agent-bus is configured.  No credentials are
read or passed beyond what each CLI loads for its own login.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

WORDS = 6
TASK = (f"In the current directory are {WORDS} files, f1.txt to f{WORDS}.txt, each holding one word. "
        "Read them one at a time, in order: one tool call (or one shell command) per file, never "
        "several at once. Don't write any files. After the last one, reply with one line, "
        "'WORDS: ' and the words in order, separated by spaces.")
CHECKIN = ("agent-bus check-in: about {left} minutes of this turn's time limit are left (it ends at "
           "about {end} UTC). Write one line of its own now, 'Progress: <what is done>; <what is left>; "
           "about N minutes left', then carry on with the task where you are. End your final reply "
           "with a line 'CHECKIN-SEEN'.")
LIMIT_S = 240  # what the check-in says the turn has; the probe itself stops at TIMEOUT_S
TIMEOUT_S = 300
PROGRESS = re.compile(r"^[ \t>*_`-]*progress\s*:", re.IGNORECASE | re.MULTILINE)


class Probe:
    def __init__(self, cli: str, mode: str, model: str | None, keep: bool):
        self.cli, self.mode, self.model, self.keep = cli, mode, model, keep
        self.dir = tempfile.mkdtemp(prefix=f"checkin-probe-{cli}-")
        self.words = [secrets.token_hex(3) for _ in range(WORDS)]
        for i, w in enumerate(self.words, 1):
            with open(os.path.join(self.dir, f"f{i}.txt"), "w") as f:
                f.write(w + "\n")
        self.log = open(os.path.join(self.dir, "events.jsonl"), "w")
        self.t0 = time.monotonic()
        self.reads = 0          # tool calls seen so far, all phases
        self.sent_at = None     # when the check-in went in
        self.reads_at_send = None
        self.events = []        # (t, phase, kind, text)
        self.texts = []         # assistant text, all phases
        self.phase = "turn1"
        self.session = None
        self.usage = {}

    def now(self) -> float:
        return round(time.monotonic() - self.t0, 2)

    def note(self, kind: str, text: str = "") -> None:
        t = self.now()
        self.events.append((t, self.phase, kind, text[:300]))
        self.log.write(json.dumps({"t": t, "phase": self.phase, "kind": kind, "text": text[:2000]}) + "\n")
        self.log.flush()
        if kind == "tool":
            self.reads += 1
        if kind == "text":
            self.texts.append((t, self.phase, text))

    def raw(self, obj) -> None:
        self.log.write(json.dumps({"t": self.now(), "phase": self.phase, "raw": obj})[:20000] + "\n")

    def env(self) -> dict:
        return {**os.environ, "AGENT_BUS_PEER": "1"}

    def checkin(self) -> str:
        end = time.strftime("%H:%M", time.gmtime(time.time() + LIMIT_S - self.now()))
        return CHECKIN.format(left=max(1, int((LIMIT_S - self.now()) // 60)), end=end)

    # --- summary -------------------------------------------------------------------------
    def summary(self) -> dict:
        final = self.texts[-1][2] if self.texts else ""
        all_text = "\n".join(t for _, _, t in self.texts)
        m = re.search(r"WORDS:\s*(.+)", all_text)
        got = m.group(1).split() if m else []
        after = [(t, ph, k, x) for t, ph, k, x in self.events if self.sent_at is not None and t >= self.sent_at]
        prog = [(t, ph) for t, ph, k, x in after if k == "text" and PROGRESS.search(x)]
        tools_after = [t for t, ph, k, x in after if k == "tool"]
        end = [t for t, ph, k, x in self.events if k == "turn_end"]
        out = {
            "cli": self.cli, "mode": self.mode, "model": self.model,
            "words_ok": got[:WORDS] == self.words,
            "marker": "CHECKIN-SEEN" in all_text,
            "checkin_sent_at_s": self.sent_at, "tool_calls_before_checkin": self.reads_at_send,
            "progress_line_after_checkin_s": prog[0][0] if prog else None,
            "progress_phase": prog[0][1] if prog else None,
            "tool_calls_after_checkin": len(tools_after),
            "turn_ends_s": end,
            "usage": self.usage,
            "session": self.session,
            "final_text": final[-300:],
        }
        # Mid-turn: the model answered the check-in before its first turn's work was done
        # (a tool call came after the Progress line, in the same phase).
        if prog:
            out["acted_mid_turn"] = any(t > prog[0][0] for t in tools_after)
        return out

    def finish(self) -> None:
        self.log.close()
        s = self.summary()
        s["scratch"] = self.dir if self.keep else "(removed)"
        print(json.dumps(s, indent=2))
        if not self.keep:
            shutil.rmtree(self.dir, ignore_errors=True)


def killpg(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def lines(proc: subprocess.Popen, p: Probe):
    deadline = time.monotonic() + TIMEOUT_S
    threading.Thread(target=lambda: (time.sleep(TIMEOUT_S), killpg(proc)), daemon=True).start()
    for line in proc.stdout:
        if time.monotonic() > deadline:
            break
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            p.raw(line)
            continue
        p.raw(obj)
        yield obj


# --- claude -------------------------------------------------------------------------------
def claude_argv(p: Probe, session: str | None, stream_in: bool) -> list[str]:
    argv = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
            "--strict-mcp-config", "--setting-sources", "user", "--tools", "Read,Glob",
            "--allowedTools", "Read,Glob", "--settings", json.dumps({"disableAllHooks": True})]
    if stream_in:
        argv += ["--input-format", "stream-json"]
    if p.model:
        argv += ["--model", p.model]
    argv += ["--resume", session] if session else ["--session-id", p.session]
    return argv


def claude_events(obj: dict, p: Probe) -> str | None:
    typ = obj.get("type")
    if typ == "assistant":
        for b in obj.get("message", {}).get("content", []) or []:
            if b.get("type") == "text" and b.get("text"):
                p.note("text", b["text"])
            elif b.get("type") == "tool_use":
                p.note("tool", json.dumps(b.get("input"))[:200])
    elif typ == "user":
        content = (obj.get("message") or {}).get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            p.note("tool_result")
        else:
            p.note("user_echo", json.dumps(content)[:300])
    elif typ == "result":
        p.note("turn_end", str(obj.get("subtype")))
        u = obj.get("usage") or {}
        p.usage[p.phase] = {k: u.get(k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                   "cache_creation_input_tokens")}
        p.usage[p.phase]["duration_ms"] = obj.get("duration_ms")
        p.usage[p.phase]["cost_usd"] = obj.get("total_cost_usd")
        return "result"
    elif typ == "system":
        p.note("system", str(obj.get("subtype")))
    return None


def user_msg(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


def run_claude(p: Probe) -> None:
    p.session = str(uuid.uuid4())
    if p.mode == "resume":
        return resume_flow(p, lambda sid: claude_argv(p, sid, False), claude_events)
    proc = subprocess.Popen(claude_argv(p, None, True), cwd=p.dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, start_new_session=True, env=p.env())
    proc.stdin.write(user_msg(TASK))
    proc.stdin.flush()
    results = 0
    for obj in lines(proc, p):
        if claude_events(obj, p) == "result":
            results += 1
            # EOF after the first result: a check-in queued as a turn of its own still runs.
            if results == 1:
                proc.stdin.close()
            p.phase = f"turn{results + 1}"
        if p.sent_at is None and obj.get("type") == "user" and p.reads >= 2:
            if p.mode == "interrupt":
                proc.stdin.write(json.dumps({"type": "control_request", "request_id": "probe-1",
                                             "request": {"subtype": "interrupt"}}) + "\n")
                proc.stdin.flush()
                p.note("interrupt_sent")
            p.sent_at, p.reads_at_send = p.now(), p.reads
            proc.stdin.write(user_msg(p.checkin()))
            proc.stdin.flush()
            p.note("checkin_sent")
    killpg(proc)


# --- codex --------------------------------------------------------------------------------
CODEX_COMMON = ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
                *[a for f in ("apps", "goals", "image_generation", "tool_suggest", "hooks", "plugins")
                  for a in ("-c", f"features.{f}=false")]]


def codex_mcp_off(cwd: str) -> list[str]:
    """Every MCP server codex would load switched off, as agent-bus's own turns do it; the probe
    refuses to run when one can't be listed or named in a `-c` override."""
    out = subprocess.run(["codex", "-c", "features.plugins=false", "-c", "features.apps=false", "mcp", "list",
                          "--json"], cwd=cwd, capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        sys.exit(f"refusing to probe: `codex mcp list` failed: {out.stderr.strip()[:300]}")
    args = []
    for d in json.loads(out.stdout):
        name = d.get("name") if isinstance(d, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            sys.exit(f"refusing to probe: can't switch off codex MCP server {name!r}")
        if d.get("enabled", True):
            args += ["-c", f"mcp_servers.{name}.enabled=false"]
    return args


def codex_argv(p: Probe, session: str | None) -> list[str]:
    model = ["-m", p.model] if p.model else []
    if session:
        return ["codex", "exec", "-C", p.dir, "resume", "--json", "--skip-git-repo-check", "--ignore-rules",
                *model, *CODEX_COMMON, *codex_mcp_off(p.dir), session, "-"]
    return ["codex", "exec", "--json", "--skip-git-repo-check", "--ignore-rules", *model, *CODEX_COMMON, *codex_mcp_off(p.dir),
            "-C", p.dir, "-"]


def codex_events(obj: dict, p: Probe) -> str | None:
    typ = obj.get("type")
    item = obj.get("item") or {}
    if typ == "thread.started":
        p.session = obj.get("thread_id")
    elif typ == "item.started" and item.get("type") == "command_execution":
        p.note("tool", item.get("command", "")[:200])
    elif typ == "item.completed" and item.get("type") == "command_execution":
        p.note("tool_result")
        return "tool_result"
    elif typ == "item.completed" and item.get("type") == "agent_message":
        p.note("text", item.get("text", ""))
    elif typ == "item.completed" and item.get("type") == "user_message":
        p.note("user_echo", json.dumps(item)[:300])
    elif typ == "turn.completed":
        p.note("turn_end")
        p.usage[p.phase] = obj.get("usage")
        return "result"
    elif typ in ("turn.failed", "error"):
        p.note("error", json.dumps(obj)[:300])
    return None


def run_codex(p: Probe) -> None:
    if p.mode == "resume":
        return resume_flow(p, lambda sid: codex_argv(p, sid), codex_events, stdin_prompt=True)
    if p.mode == "queue":
        proc = subprocess.Popen(codex_argv(p, None), cwd=p.dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, start_new_session=True, env=p.env())
        proc.stdin.write(TASK)
        proc.stdin.close()
        for obj in lines(proc, p):
            if codex_events(obj, p) == "tool_result" and p.sent_at is None and p.reads >= 2 and p.session:
                p.sent_at, p.reads_at_send = p.now(), p.reads
                q = subprocess.run(["codex", "queue", "--thread", p.session, "--message", p.checkin()],
                                   cwd=p.dir, capture_output=True, text=True, env=p.env(), timeout=60)
                p.note("checkin_sent", f"codex queue exit {q.returncode}: {(q.stdout + q.stderr)[-300:]}")
        killpg(proc)
        return
    return codex_app_server_steer(p)


def codex_app_server_steer(p: Probe) -> None:
    model = ["-c", f'model="{p.model}"'] if p.model else []
    proc = subprocess.Popen(["codex", "app-server", *CODEX_COMMON, *codex_mcp_off(p.dir), *model], cwd=p.dir, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True,
                            env=p.env())
    ids = iter(range(1, 1000))

    def call(method: str, params: dict) -> int:
        i = next(ids)
        proc.stdin.write(json.dumps({"id": i, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        return i

    call("initialize", {"clientInfo": {"name": "checkin-probe", "version": "0"}})
    proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
    start = call("thread/start", {"cwd": p.dir, "sandbox": "read-only", "approvalPolicy": "never"})
    turn = None
    steer_id = None
    for obj in lines(proc, p):
        method = obj.get("method")
        params = obj.get("params") or {}
        if obj.get("id") == start and "result" in obj:
            p.session = ((obj["result"].get("thread") or {}).get("id"))
            call("turn/start", {"threadId": p.session, "input": [{"type": "text", "text": TASK}]})
        elif steer_id is not None and obj.get("id") == steer_id and "method" not in obj:
            p.note("steer_reply", json.dumps(obj)[:300])
        elif "id" in obj and "method" in obj:  # a server request (an approval): refuse it
            proc.stdin.write(json.dumps({"id": obj["id"], "error": {"code": -32000, "message": "probe"}}) + "\n")
            proc.stdin.flush()
        elif method == "turn/started":
            turn = (params.get("turn") or {}).get("id")
        elif method == "item/started" and (params.get("item") or {}).get("type") == "commandExecution":
            p.note("tool", str(params["item"].get("command"))[:200])
        elif method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "commandExecution":
                p.note("tool_result")
                if p.sent_at is None and p.reads >= 2 and turn:
                    p.sent_at, p.reads_at_send = p.now(), p.reads
                    steer_id = call("turn/steer", {"threadId": p.session, "expectedTurnId": turn,
                                                   "input": [{"type": "text", "text": p.checkin()}]})
                    p.note("checkin_sent")
            elif item.get("type") == "agentMessage":
                p.note("text", item.get("text", ""))
            elif item.get("type") == "userMessage":
                p.note("user_echo", json.dumps(item)[:300])
        elif method == "thread/tokenUsage/updated":
            p.usage["turn1"] = params.get("tokenUsage")
        elif method == "turn/completed":
            p.note("turn_end", str((params.get("turn") or {}).get("status")))
            break
    killpg(proc)


# --- agy ----------------------------------------------------------------------------------
def agy_mcp_check() -> None:
    """agy has no per-session MCP switch: refuse to probe while any server other than agent-bus
    (which refuses a peer every tool) is configured, as agent-bus's own turns do."""
    from pathlib import Path
    base = Path.home() / ".gemini" / "config"
    for f in [base / "mcp_config.json", *base.glob("plugins/*/mcp_config.json"), *base.glob("plugins/*/mcp.json")]:
        if not f.exists():
            continue
        text = f.read_text().strip()
        servers = (json.loads(text).get("mcpServers") or {}) if text else {}
        live = [n for n, spec in servers.items() if f.name == "mcp.json"
                or (n != "agent-bus" and not (isinstance(spec, dict) and spec.get("disabled")))]
        if live:
            sys.exit(f"refusing to probe: {f} configures MCP servers {live}; remove them first")


AGY_DENY = json.dumps({"permissions": {"deny": ["command(*)", "write_file(*)", "execute_url(*)"]}})


def agy_argv(p: Probe, session: str | None, stream_in: bool, prompt: str | None) -> list[str]:
    argv = ["agy", "--sandbox", "--disable-slash-commands", "--output-format", "stream-json",
            "--settings", AGY_DENY]
    if p.model:
        argv += ["--model", p.model]
    if session:
        argv += ["--conversation", session]
    if stream_in:
        argv += ["--input-format", "stream-json"]
    else:
        argv += ["--print", prompt]
    return argv


def agy_events(obj: dict, p: Probe) -> str | None:
    ev = obj.get("event")
    if ev == "init":
        p.session = obj.get("conversation_id") or p.session
    elif ev == "step_update":
        su = obj.get("step_update") or {}
        p.session = su.get("conversation_id") or p.session
        kind, state = su.get("step_type"), su.get("state")
        if kind == "tool" and state == "ACTIVE" and ("tool", su.get("step_index")) not in p.__dict__.setdefault("seen", set()):
            p.seen.add(("tool", su.get("step_index")))
            p.note("tool", json.dumps(su.get("tool_info") or {})[:200])
        elif kind == "tool" and state in ("DONE", "ERROR"):
            p.note("tool_result", state)
            return "tool_result"
        elif kind == "agent_response" and state == "DONE":
            p.note("text", "".join(p.__dict__.setdefault("deltas", {}).pop(su.get("step_index"), [])))
        elif kind == "agent_response" and su.get("text_delta"):
            p.__dict__.setdefault("deltas", {}).setdefault(su.get("step_index"), []).append(su["text_delta"])
        elif kind == "user_input":
            if state == "DONE" or state == "ACTIVE":
                p.note("user_echo", state)
    elif ev == "result":
        res = obj.get("result") or {}
        p.session = res.get("conversation_id") or p.session
        p.note("turn_end", str(res.get("status")))
        p.usage[p.phase] = res.get("usage")
        return "result"
    return None


def agy_msg(text: str) -> str:
    # agy 1.5.21's stream input: {"event": "user", "message": {"content": <string or blocks>}}
    # (its error messages: 'missing the "event" field', '"user" message is missing the "message" field').
    return json.dumps({"event": "user", "message": {"role": "user", "content": text}}) + "\n"


def run_agy(p: Probe) -> None:
    agy_mcp_check()
    if p.mode == "resume":
        return resume_flow(p, lambda sid, prompt=None: agy_argv(p, sid, False, prompt), agy_events, argv_prompt=True)
    proc = subprocess.Popen(agy_argv(p, None, True, None), cwd=p.dir, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                            env=p.env())
    threading.Thread(target=lambda: [p.note("stderr", l.strip()) for l in proc.stderr], daemon=True).start()
    proc.stdin.write(agy_msg(TASK))
    proc.stdin.flush()
    results = 0
    for obj in lines(proc, p):
        r = agy_events(obj, p)
        if r == "tool_result" and p.sent_at is None and p.reads >= 2:
            p.sent_at, p.reads_at_send = p.now(), p.reads
            proc.stdin.write(agy_msg(p.checkin()))
            proc.stdin.flush()
            p.note("checkin_sent")
        elif r == "result":
            results += 1
            p.phase = f"turn{results + 1}"
            if results >= 2 or p.sent_at is None:
                break
            # The check-in may run as a turn of its own: let it, then stop.
            proc.stdin.close()
    killpg(proc)


# --- interrupt and resume (all CLIs) ------------------------------------------------------
def resume_flow(p: Probe, argv_for, parse, stdin_prompt: bool = False, argv_prompt: bool = False) -> None:
    def start(session, prompt):
        argv = argv_for(session, prompt) if argv_prompt else argv_for(session)
        stdin = subprocess.PIPE if (stdin_prompt or not argv_prompt) else subprocess.DEVNULL
        proc = subprocess.Popen(argv, cwd=p.dir, stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, start_new_session=True, env=p.env())
        if stdin == subprocess.PIPE:
            proc.stdin.write(prompt)
            proc.stdin.close()
        return proc

    proc = start(None, TASK)
    stopped = False
    for obj in lines(proc, p):
        if parse(obj, p) == "result":
            break
        if p.reads >= 2 and any(k == "tool_result" for _, _, k, _ in p.events[-1:]) and p.session:
            p.note("stop_sent")
            killpg(proc)
            stopped = True
            break
    killpg(proc)
    if not stopped:
        p.note("note", "turn ended before the stop point")
        return
    p.phase = "resumed"
    p.sent_at, p.reads_at_send = p.now(), p.reads
    p.note("checkin_sent")
    proc = start(p.session, p.checkin())
    first = None
    for obj in lines(proc, p):
        if first is None:
            first = p.now()
            p.note("resume_first_event")
        if parse(obj, p) == "result":
            break
    killpg(proc)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cli", choices=["claude", "codex", "agy"])
    ap.add_argument("mode", choices=["steer", "queue", "interrupt", "resume"])
    ap.add_argument("--model")
    ap.add_argument("--keep", action="store_true", help="keep the scratch directory and its events.jsonl")
    a = ap.parse_args()
    if a.mode == "queue" and a.cli != "codex" or a.mode == "interrupt" and a.cli != "claude":
        ap.error(f"{a.mode} is only for {'codex' if a.mode == 'queue' else 'claude'}")
    p = Probe(a.cli, a.mode, a.model, a.keep)
    try:
        {"claude": run_claude, "codex": run_codex, "agy": run_agy}[a.cli](p)
    finally:
        p.finish()
    return 0


if __name__ == "__main__":
    sys.exit(main())
