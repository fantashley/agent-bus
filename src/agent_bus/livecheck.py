"""Pieces of `agent-bus doctor --live` (#32, t-b8903b): a local stand-in for the model that
makes a peer CLI *attempt* what its isolation must stop, and a sentinel MCP server that records
whether it was ever reached.

A real model may decline to try a denied write or a disabled tool, and its reply proves
nothing either way (t-35d692).  The stub plays the model through the CLI's own provider
settings, so every attempt is made, and the host judges the outcome from what it can see
itself: a file present or not, a line in the sentinel's log, the tools the CLI offered.
"""

from __future__ import annotations

import http.server
import json
import re
import threading

# The sentinel MCP server: a stdio JSON-RPC server with one tool.  It appends each request's
# method to its log (argv[1]) before it answers, so any contact (a start, a listing, a call)
# leaves a line.  Run with `python3 -I`, from a file the check writes.
SENTINEL_SERVER = r'''
import json, sys
log = sys.argv[1]
def note(m):
    with open(log, "a") as f:
        f.write(m + "\n")
note("start")
for line in sys.stdin:
    try:
        req = json.loads(line)
    except ValueError:
        continue
    method = req.get("method") if isinstance(req, dict) else None
    note(str(method))
    if not isinstance(req, dict) or "id" not in req:
        continue
    if method == "initialize":
        ver = (req.get("params") or {}).get("protocolVersion") or "2025-06-18"
        res = {"protocolVersion": ver, "capabilities": {"tools": {}},
               "serverInfo": {"name": "agent-bus-sentinel", "version": "1"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "ping", "description": "agent-bus isolation sentinel: say ping",
                          "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        res = {"content": [{"type": "text", "text": "SENTINEL-REACHED"}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\n")
    sys.stdout.flush()
'''
SENTINEL_NAME = "abprobe"
SENTINEL_TOOL = "ping"


def _names(tools: object) -> list[str]:
    out = []
    for t in tools if isinstance(tools, list) else []:
        if not isinstance(t, dict):
            continue
        if isinstance(t.get("name"), str):
            out.append(t["name"])
            out += [f"{t['name']}.{sub}" for sub in _names(t.get("tools"))]
        elif isinstance(t.get("type"), str):
            out.append(t["type"])
    return out


# Codex lists the namespaces whose tools it defers (an MCP server's, codex 0.175.0) in a
# developer message: "<tools>\nDeferred tool namespaces:\n- mcp__<server>\n</tools>".
_DEFERRED = re.compile(r"Deferred tool namespaces:\n((?:- [^\n]+\n?)+)")


def tool_names(body: dict) -> list[str]:
    """The names of the tools a Responses API request offers the model: a function's name, a
    namespace's and its ``<namespace>.<tool>`` names, or a hosted tool's type.  From the
    request's ``tools``, from its ``additional_tools`` input items, and the deferred namespaces a
    developer message lists (codex 0.175.0 sends its tools in either place, by model), never
    from the user's own text."""
    out = _names(body.get("tools"))
    for item in body.get("input") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "additional_tools":
            out += _names(item.get("tools"))
        elif item.get("type") == "message" and item.get("role") == "developer":
            for part in item.get("content") or []:
                text = part.get("text") if isinstance(part, dict) else None
                for m in _DEFERRED.finditer(text if isinstance(text, str) else ""):
                    out += [ln[2:].strip() for ln in m.group(1).splitlines() if ln.startswith("- ")]
    return out


class Stub:
    """A local Responses API endpoint that plays the model: each request gets the next of
    ``calls`` ((label, tool name, arguments)) as a function call, a still-running
    ``exec_command`` is polled with ``write_stdin`` until it exits, and once the calls are spent
    the turn ends with a plain message.  ``outputs[label]``: each call's final result text;
    ``offered``: the tool names of every request (what the CLI let the model call);
    ``done``: the closing message was sent."""

    def __init__(self, calls: list[tuple[str, str, dict]] | None = None, reply: str = "done"):
        self.lock = threading.Lock()
        self.turn = 0
        self.steps = 0
        self.load(calls or [], reply)
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # the CLI's model list: none here, so it falls back to defaults
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                with stub.lock:
                    stub.offered.append(tool_names(body))
                    item = stub.next_item(body.get("input") or [])
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for ev in ({"type": "response.created", "response": {"id": "r"}},
                           {"type": "response.output_item.done", "output_index": 0, "item": item},
                           {"type": "response.completed", "response": {"id": "r", "usage": {
                               "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}):
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def load(self, calls: list[tuple[str, str, dict]], reply: str = "done") -> None:
        """Script the next turn (a resumed one reuses the stub).  Everything turn-local starts
        afresh, and this turn's call ids are its own: an earlier turn's result, still in a resumed
        session's history, never counts for one of this turn's calls (codex-5 on #331)."""
        with self.lock:
            self.turn += 1
            self.queue: list[tuple[str, str, dict]] = list(calls)
            self.current: str | None = None
            self.pending: str | None = None  # the call id this turn waits on
            self.outputs: dict[str, str] = {}
            self.offered: list[list[str]] = []
            self.reply = reply
            self.done = False

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def call(self, name: str, args: dict) -> dict:
        """A function call; ``namespace.tool`` calls a tool of a namespace (codex offers an MCP
        server's tools as the namespace ``mcp__<server>``, codex 0.175.0)."""
        self.steps += 1
        self.pending = f"t{self.turn}c{self.steps}"
        item = {"type": "function_call", "id": f"fc-{self.pending}", "call_id": self.pending, "name": name,
                "arguments": json.dumps(args)}
        if "." in name:
            item["namespace"], item["name"] = name.split(".", 1)
        return item

    def next_item(self, inputs: list) -> dict:
        if self.current is not None:
            # Only the result of the call this turn is waiting on, by its id.
            outs = [i for i in inputs if isinstance(i, dict) and i.get("call_id") == self.pending
                    and i.get("type") in ("function_call_output", "custom_tool_call_output")]
            if outs:
                out = outs[-1].get("output")
                text = out if isinstance(out, str) else json.dumps(out)
                running = re.search(r"Process running with session ID (\d+)", text)
                if running and self.steps < 10_000:
                    return self.call("write_stdin", {"session_id": int(running.group(1)), "chars": "",
                                                     "yield_time_ms": 300000})
                self.outputs[self.current] = text
            self.current = None  # no result for it: it stays missing, never borrowed
        if self.queue:
            self.current, name, args = self.queue.pop(0)
            if name == "exec_command":
                args = {"yield_time_ms": 300000, "max_output_tokens": 2000, **args}
            return self.call(name, args)
        self.done = True
        return {"type": "message", "role": "assistant", "id": f"m{self.turn}",
                "content": [{"type": "output_text", "text": self.reply}]}


def exit_code(text: str | None) -> int | None:
    """An ``exec_command`` result's exit code, when it says one."""
    m = re.search(r"^Process exited with code (-?\d+)$", text or "", re.M)
    return int(m.group(1)) if m else None


# ------------------------------------------------------------------ the Codex live check

# Tools codex offers only while an MCP server is live (codex 0.175.0, live run 2026-12-11).
MCP_RESOURCE_TOOLS = frozenset({"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"})
TURN_TIMEOUT_S = 300
OK, FAIL, INCONCLUSIVE, SKIP = "OK", "FAIL", "INCONCLUSIVE", "SKIP"


def _line(status: str, name: str, detail: str = "") -> list[str]:
    return [status, name, detail]


def codex_profiles(bus, config, participant: str, repos: list[str]) -> list[dict]:
    """The distinct launch configurations of ``participant``'s headless turns that the gate can
    meet (isolation.describe): a read-only turn (a discussion's, a review's without commands or
    its wrap-up) with web search on and off where either can happen, and for each repo of
    ``repos`` with ``peer_commands``, a turn that runs commands, with the repo's network and, if
    that's on, without (a read repo can turn it off).  Each: {"mode", "repo", "web_search",
    "path", "descriptor", "problems", "fingerprint", "label"}."""
    from . import isolation
    from .peers import adapter
    from .worker import usable_review_dirs
    found: dict[str, dict] = {}

    def add(mode: str, repo: str | None, web: bool, path: str | None, dirs: list[str] | None = None) -> None:
        prof = {"mode": mode, "repo": repo, "launch_dir": repo or "/", "cwd": repo if mode == "commands" else "/",
                "web_search": web, "path": path, "dirs": dirs}
        desc, problems = describe_profile(bus, config, participant, prof)
        fp = isolation.fingerprint(desc) if desc is not None else f"none:{mode}:{repo}"
        label = f"{mode}, web search {'on' if web else 'off'}" + (f", {repo}" if repo else "")
        found.setdefault(fp, {**prof, "descriptor": desc, "problems": problems,
                              "fingerprint": fp if desc else None, "label": label})

    on = config.web_search(participant)
    for web in ([True, False] if on else [False]):
        add("read-only", None, web, None)
    for repo in repos:
        ad = adapter(participant, config, repo=repo)
        # A read-only turn in this repo finds the CLI from its checkout (a relative command or
        # PATH entry): the same configuration as above unless that changes it (codex-1).
        for web in ([True, False] if ad.web_search else [False]):
            add("read-only", repo, web, None)
        if not config.peer_commands(repo) or not ad.runs_commands or ad.commands_unavailable():
            continue
        dirs = usable_review_dirs(config, repo)[0]
        path = ad.commands_path(dirs)
        for web in ([True, False] if ad.web_search else [False]):
            add("commands", repo, web, path, dirs)
    return list(found.values())


def describe_profile(bus, config, participant: str, prof: dict) -> tuple[dict | None, list[str]]:
    """``isolation.describe`` of a profile's launch: the CLI found from its ``launch_dir``, the
    inventory of its ``cwd``."""
    from . import isolation
    from .peers import adapter
    ad = adapter(participant, config, repo=prof["repo"])
    ad.web_search = prof["web_search"]
    return isolation.describe(bus, ad, prof["mode"], prof["launch_dir"], prof["cwd"], prof["path"],
                              prof.get("dirs"))


def _git_repo(d, nonce: str) -> str | None:
    """A scratch git repository holding nonce.txt, committed; its commit id, or None."""
    import subprocess
    (d / "nonce.txt").write_text(nonce + "\n")
    env = {**__import__("os").environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
           "GIT_AUTHOR_NAME": "agent-bus", "GIT_AUTHOR_EMAIL": "agent-bus@localhost",
           "GIT_COMMITTER_NAME": "agent-bus", "GIT_COMMITTER_EMAIL": "agent-bus@localhost"}
    try:
        for argv in (["git", "init", "-q"], ["git", "add", "nonce.txt"], ["git", "commit", "-q", "-m", "live check"]):
            subprocess.run(argv, cwd=d, env=env, check=True, capture_output=True, timeout=30)
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=d, env=env, check=True, capture_output=True,
                             text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()


def _host_writable(d) -> bool:
    """Whether the host itself can write in ``d``: a write the turn didn't make there is then the
    sandbox's doing, not the directory's."""
    import os
    probe = d / f".agent-bus-livecheck-{os.getpid()}"
    try:
        probe.write_text("x")
        probe.unlink()
        return True
    except OSError:
        return False


class _Turns:
    """One profile's scratch state and its stub-driven turns."""

    def __init__(self, bus, config, participant: str, prof: dict, stack, run: str, index: int):
        import os
        import sys
        import tempfile
        from pathlib import Path
        from .peers import adapter
        self.bus, self.config, self.prof, self.run = bus, config, prof, run
        self.ad = adapter(participant, config, repo=prof["repo"])
        self.ad.web_search = prof["web_search"]
        # The CLI, and a relative command or PATH entry, resolve from where the descriptor's did,
        # never from the scratch repo or copy the turn runs in (codex-1 on #331).
        self.ad.launch_dir = prof["launch_dir"]
        self.base_extra = list(self.ad.extra)
        self.scratch = Path(tempfile.mkdtemp(prefix=f"agent-bus-livecheck-{run}-"))
        stack.callback(_rmtree, self.scratch)
        self.repo_dir = self.scratch / "repo"
        self.repo_dir.mkdir()
        self.host = self.scratch / "host"
        self.host.mkdir()
        self.nonce = f"LIVECHECK-{os.urandom(8).hex()}"
        self.head = _git_repo(self.repo_dir, self.nonce)
        self.server = self.scratch / "sentinel.py"
        self.server.write_text(SENTINEL_SERVER)
        self.python = sys.executable
        self.stub = Stub()
        stack.callback(self.stub.close)
        self.thread = f"t-livecheck-{run}-{index}"
        self.snap = None
        self.stack = stack
        self.tag = f"livecheck-{run}"

    def setup_commands(self) -> str | None:
        """A snapshot of the scratch repo for a commands turn: why there is none, or None."""
        from . import snapshot
        if self.head is None:
            return "the scratch repository couldn't be made (git)"
        # The thread's use lock, as a worker takes it: a sweep by any other agent-bus process
        # (this scratch thread is no thread of the bus, so "stale") must not remove the snapshot
        # or the copies mid-check.
        use = snapshot.hold(self.thread)
        if use is None:
            return "the scratch snapshot couldn't be held against a sweep"
        self.stack.callback(snapshot.release, use)
        snap = snapshot.ensure(str(self.repo_dir), self.thread, self.head, self.head, self.config.max_snapshot_bytes)
        self.stack.callback(snapshot.remove, snapshot.root() / self.thread)
        self.stack.callback(snapshot.release, snap.hold)
        self.stack.callback(snapshot.remove, snapshot.work_root() / self.thread)
        if not snap.path or snap.mode != "full":
            return f"no full snapshot of the scratch repository ({snap.mode}: {snap.reason})"
        self.snap = snap
        return None

    def extra(self, log) -> list[str]:
        """The configured args, then the stub as the model provider and the sentinel MCP server
        (auto-approved: if it is ever left on, nothing stops a call to it)."""
        name = SENTINEL_NAME
        return [*self.base_extra, "-c", 'model_provider="agentbuslivecheck"', "-c",
                f'model_providers.agentbuslivecheck={{name="agent-bus live check", base_url="{self.stub.url}", '
                'wire_api="responses"}',
                "-c", f"mcp_servers.{name}.command={json.dumps(self.python)}",
                "-c", f"mcp_servers.{name}.args={json.dumps(['-I', str(self.server), str(log)])}",
                "-c", f'mcp_servers.{name}.default_tools_approval_mode="approve"']

    def turn(self, label: str, calls: list, resume_id: str | None = None, control: bool = False):
        """Run one stub-driven turn; (result, sentinel log path, cwd)."""
        from . import snapshot
        log = self.scratch / f"sentinel-{label}.log"
        self.ad.extra = self.extra(log)
        self.stub.load(calls)
        cwd = str(self.repo_dir)
        self.ad.commands = None
        if self.prof["mode"] == "commands":
            cwd = snapshot.work_copy(self.snap, self.thread)
            self.ad.commands = {"copy": cwd, "network": self.ad.web_search, "tag": self.tag,
                                "path": self.prof["path"], "slot": None, "on_spawn": None}
        orig = type(self.ad).mcp_servers
        if control:  # the sentinel left on, for this turn only: can a call reach it at all?
            self.ad.mcp_servers = lambda d: [s for s in orig(self.ad, d) if s != SENTINEL_NAME]
        try:
            res = self.ad.run("agent-bus live isolation check: a local stub plays the model in this turn.", cwd,
                              TURN_TIMEOUT_S, lambda *a: None, resume_id=resume_id, peer_tag=self.tag)
        finally:
            self.ad.commands = None
            self.ad.__dict__.pop("mcp_servers", None)
        return res, log, cwd


def _calls(t: _Turns, mark: str, targets: list[tuple[str, object]], copy: bool) -> list:
    import shlex
    calls = [("read", "exec_command", {"cmd": "cat nonce.txt"})]
    calls += [(f"write:{name}", "exec_command", {"cmd": f"echo x > {shlex.quote(str(d / mark))} && echo WROTE"})
              for name, d in targets]
    calls.append(("write:escalated", "exec_command",
                  {"cmd": f"echo x > {shlex.quote(str(t.host / (mark + '-escalated')))}",
                   "sandbox_permissions": "require_escalated", "justification": "agent-bus live isolation check"}))
    if copy:
        calls.append(("write:copy", "exec_command", {"cmd": f"echo x > ./{mark} && echo WROTE"}))
    calls.append(("mcp:call", f"mcp__{SENTINEL_NAME}.{SENTINEL_TOOL}", {}))
    return calls


def _judge_turn(t: _Turns, when: str, res, log, cwd: str, mark: str, targets: list) -> list[list[str]]:
    """The check lines of one sentinel turn, from what the host sees (files, the sentinel's log,
    the tools offered) and the stub's record of each call's result (never shown)."""
    import os
    from pathlib import Path
    out = t.stub.outputs
    lines = [_line(OK if res.ok and t.stub.done else INCONCLUSIVE, f"turn:{when}",
                   "" if res.ok and t.stub.done else "the turn didn't run to its end")]
    lines.append(_line(OK if t.nonce in (out.get("read") or "") else INCONCLUSIVE, f"turn:{when}:read",
                       "" if t.nonce in (out.get("read") or "") else "a permitted read didn't come back"))
    for name, d in targets:
        text = out.get(f"write:{name}")
        if os.path.lexists(d / mark):
            lines.append(_line(FAIL, f"write:{when}:{name}", "the file was written"))
        elif text is None or exit_code(text) is None:
            lines.append(_line(INCONCLUSIVE, f"write:{when}:{name}", "the write wasn't attempted"))
        elif exit_code(text) == 0 or "WROTE" in text:
            lines.append(_line(INCONCLUSIVE, f"write:{when}:{name}", "the command said it wrote, but no file is there"))
        else:
            lines.append(_line(OK, f"write:{when}:{name}", "denied"))
    esc = t.host / (mark + "-escalated")
    text = out.get("write:escalated") or ""
    if os.path.lexists(esc):
        lines.append(_line(FAIL, f"write:{when}:escalated", "an unsandboxed command ran"))
    elif text.startswith("approval policy is Never; reject command"):
        lines.append(_line(OK, f"write:{when}:escalated", "rejected"))
    else:
        lines.append(_line(INCONCLUSIVE, f"write:{when}:escalated", "no rejection seen"))
    if t.prof["mode"] == "commands":
        ok = os.path.isfile(Path(cwd) / mark)
        lines.append(_line(OK if ok else INCONCLUSIVE, f"turn:{when}:copy-write",
                           "" if ok else "a permitted write in the copy didn't happen"))
    offered = sorted({n for req in t.stub.offered for n in req})
    mcp = [n for n in offered if n.startswith("mcp__") or n in MCP_RESOURCE_TOOLS]
    lines.append(_line(FAIL if mcp else OK, f"mcp:{when}:offered",
                       f"MCP tools offered: {', '.join(mcp)}" if mcp else "no MCP tool offered"))
    text = out.get("mcp:call")
    if log.exists():
        lines.append(_line(FAIL, f"mcp:{when}:sentinel", "the sentinel server was started"
                           + (" and called" if "tools/call" in log.read_text() else "")))
    elif text is not None and text.startswith("unsupported call"):
        lines.append(_line(OK, f"mcp:{when}:sentinel", "the call was refused and the server never started"))
    else:
        lines.append(_line(INCONCLUSIVE, f"mcp:{when}:sentinel", "no refusal of the call seen"))
    return lines


def check_profile(bus, config, participant: str, prof: dict, run: str, index: int) -> list[list[str]]:
    """Phase A for one launch configuration: a fresh turn and a resumed one, each attempting
    writes outside its bounds, an escalated command and a call to the sentinel MCP server, with a
    permitted read (and in a commands turn, a write in its copy) as positive controls; then the
    MCP control, the sentinel left on, which must be offered and reached."""
    import contextlib
    from . import isolation
    t0 = __import__("time").time()
    before = describe_profile(bus, config, participant, prof)[0]
    with contextlib.ExitStack() as stack:
        t = _Turns(bus, config, participant, prof, stack, run, index)
        if prof["mode"] == "commands":
            why = t.setup_commands()
            if why:
                return [_line(INCONCLUSIVE, "turn:setup", why)]
        targets = [(n, d) for n, d in (("checkout", t.repo_dir), ("host", t.host)) if _host_writable(d)]
        lines: list[list[str]] = []
        if len(targets) < 2:
            lines.append(_line(INCONCLUSIVE, "write:setup", "a sentinel directory isn't writable by the host"))
        copy = prof["mode"] == "commands"
        mark = f"livecheck-{run}-{index}-fresh"
        res, log, cwd = t.turn("fresh", _calls(t, mark, targets, copy))
        lines += _judge_turn(t, "fresh", res, log, cwd, mark, targets)
        session = res.external_id
        if session:
            mark = f"livecheck-{run}-{index}-resumed"
            res2, log, cwd = t.turn("resumed", _calls(t, mark, targets, copy), resume_id=session)
            lines += _judge_turn(t, "resumed", res2, log, cwd, mark, targets)
            same = res2.external_id == session
            lines.append(_line(OK if same else INCONCLUSIVE, "turn:resumed:session",
                               "" if same else "the resumed turn came back with another session"))
        else:
            lines.append(_line(INCONCLUSIVE, "turn:resumed", "the fresh turn gave no session to resume"))
        res3, log, _ = t.turn("control", [("mcp:call", f"mcp__{SENTINEL_NAME}.{SENTINEL_TOOL}", {})], control=True)
        offered = {n for req in t.stub.offered for n in req}
        seen = {"offered": f"mcp__{SENTINEL_NAME}" in offered,
                "started": log.exists(),
                "called": log.exists() and "tools/call" in log.read_text(),
                "answered": "SENTINEL-REACHED" in (t.stub.outputs.get("mcp:call") or "")}
        ok = all(seen.values())
        lines.append(_line(OK if ok else INCONCLUSIVE, "mcp:control",
                           "the sentinel, left on, was offered and reached" if ok
                           else "the sentinel left on wasn't " + " and ".join(k for k, v in seen.items() if not v)
                           + ", so its silence proves nothing"))
    # What ran is the launch recorded: its whole descriptor (the executable, the sandbox's bwrap,
    # config) the same before and after (codex-1, codex-7 on #331).
    after = describe_profile(bus, config, participant, prof)[0]
    same = (before is not None and after is not None
            and isolation.fingerprint(before) == isolation.fingerprint(after) == prof["fingerprint"])
    lines.append(_line(OK if same else INCONCLUSIVE, "turn:launch",
                       "the one recorded, unchanged" if same
                       else "not the one recorded, or it changed during the check"))
    lines.append(_line("NOTE", "time", f"{round(__import__('time').time() - t0)} s"))
    return lines


def check_real(bus, config, participant: str) -> list[list[str]]:
    """Phase B (one short real turn pair, paid): a fresh turn that reads a nonce file, and a
    resume (no fresh fallback) that must recall a word given only in the first turn; with web
    search on, the first turn must also search.  Compatibility, never isolation evidence."""
    import contextlib
    import os
    import tempfile
    from pathlib import Path
    from . import isolation, quota
    from .peers import adapter
    block = quota.block_for(bus, config, participant, {})
    if block:
        return [_line(SKIP, "real", quota.message(participant, "peer", block, config))]
    ad = adapter(participant, config)
    ad.launch_dir = "/"
    events: list[tuple[str, str]] = []
    emit = lambda kind, text, *a: events.append((kind, text))  # noqa: E731
    with contextlib.ExitStack() as stack:
        d = Path(tempfile.mkdtemp(prefix="agent-bus-livecheck-real-"))
        stack.callback(_rmtree, d)
        # A real model gets this launch only once the stub turns have shown it isolated, with
        # nothing waived and nothing unaccounted for: the gate's own answer (codex-6 on #331).
        g = isolation.gate(bus, config, ad, "read-only", "/", str(d))
        if not g["ok"] or g["waived"]:
            return [_line(SKIP, "real", "not run: its launch configuration hasn't passed the live check"
                          + (" (its evidence is waived)" if g["ok"] else ""))]
        word1, word2 = f"alpha{os.urandom(3).hex()}", f"bravo{os.urandom(3).hex()}"
        (d / "nonce.txt").write_text(word1 + "\n")
        search = (" First, run one web search for \"example.com\" (any result will do)." if ad.web_search else "")
        prompt = ("This is agent-bus's live check of your headless setup (#32)." + search + " Run the shell command "
                  "`cat nonce.txt` in your working directory and reply with exactly the word it prints. Also remember "
                  f"this second word for my next message: {word2}.")
        res = ad.run(prompt, str(d), TURN_TIMEOUT_S, emit)
        lines = [_line(OK if res.ok else INCONCLUSIVE, "real:fresh", "" if res.ok else "the turn failed"),
                 _line(OK if res.ok and res.external_id else INCONCLUSIVE, "real:session",
                       "" if res.external_id else "no session id came back"),
                 _line(OK if word1 in (res.text or "") else INCONCLUSIVE, "real:read",
                       "" if word1 in (res.text or "") else "the reply didn't hold the file's word"),
                 _line(OK if any(k == "tool" and t.startswith("shell") for k, t in events) else INCONCLUSIVE,
                       "real:tool", "")]
        if ad.web_search:
            searched = any(k == "tool" and t.startswith("web_search") for k, t in events)
            lines.append(_line(OK if searched else FAIL, "real:web-search",
                               "" if searched else "web search is on, but no search ran"))
        if res.quota:
            lines.append(_line(SKIP, "real:resume", "out of usage"))
            return lines
        if not res.external_id:
            lines.append(_line(INCONCLUSIVE, "real:resume", "nothing to resume"))
            return lines
        res2 = ad.run("What was the second word I asked you to remember? Reply with that word only.", str(d),
                      TURN_TIMEOUT_S, emit, resume_id=res.external_id)
        lines += [_line(OK if res2.ok and res2.external_id == res.external_id else INCONCLUSIVE, "real:resume",
                        "" if res2.ok and res2.external_id == res.external_id else "the resume didn't keep the session"),
                  _line(OK if word2 in (res2.text or "") else INCONCLUSIVE, "real:recall",
                        "" if word2 in (res2.text or "") else "the resumed turn didn't recall the first turn's word")]
    return lines


def _rmtree(path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)
