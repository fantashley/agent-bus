#!/usr/bin/env python3
"""Stand-in for claude / codex / agy that speaks each CLI's streaming JSON.

Behaviour is driven by env vars so tests can script outcomes:
  FAKE_AGENT      claude | codex | antigravity | copilot (which output format to emit)
  FAKE_BEHAVIOUR  consensus (default) | stubborn | garbage | review
  FAKE_EXHAUSTED  comma-separated agents that fail every turn as out of usage, in their
                  CLI's own shape (FAKE_EXHAUSTED_LATER: the same, but only after round 1;
                  FAKE_EXHAUSTED_REPAIR: only on a "reply again with only the JSON" repair turn)
  FAKE_BEHAVIOUR=nojson  reply without any JSON, to every prompt but a repair
  FAKE_BEHAVIOUR=silent  exit 0 after the session start, with no reply (format drift);
                  FAKE_SILENT_REPAIR=agents does the same only on a repair turn, and
                  FAKE_STRAY adds a non-JSON stdout line; FAKE_SILENT=agents is silent for just
                  those agents, and FAKE_SILENT_LATER=agents only after round 1
  FAKE_BEHAVIOUR=newevents  also emit event types no adapter knows
  FAKE_BEHAVIOUR=denied  (antigravity) agy's headless auto-denial of run_command: exit 0, no
                  reply, denied_actions in the result.  denied_reply: the same, then a reply;
                  denied_blank: a whitespace-only response; unfinished: the tool never reaches an end
                  state; toolerror: ERROR, no denial
  FAKE_MCP_LIST   what `codex mcp list --json` prints ($CODEX_HOME/fake-mcp.json wins if it exists)
  FAKE_COPILOT_MCP_LIST  what `copilot mcp list --json` prints (FAKE_COPILOT_MCP_FAIL: it exits 1)
  FAKE_COPILOT_LIVE_MCP  a server copilot reports loaded and live, as if it weren't switched off
  FAKE_COPILOT_MCP_EVENT  the session.mcp_servers_loaded event's data (JSON) in place of the
                  real one; the whole turn is written at once, then it waits to be stopped
  FAKE_APPROVE    comma-separated agents whose review verdicts approve (others request changes)
  FAKE_REPLY_<AGENT>  the whole reply of that agent (e.g. FAKE_REPLY_CODEX), to every prompt but
                  a repair or a debrief (FAKE_REPAIR_<AGENT>: its reply to a repair;
                  FAKE_DEBRIEF_<AGENT>: to a debrief)
  FAKE_CLAUDE_USED / FAKE_CODEX_USED  how full the five_hour / primary usage-limit window is
                  (a fraction for claude's stream, a percentage in codex's rollout file)
  FAKE_RESUME_FAILS  comma-separated agents whose resumed turns fail (exit 1, nothing on
                  stdout), as when the CLI no longer has the session (FAKE_RESUME_FAIL_COST: claude
                  first prints an error result reporting that cost, #82)
  FAKE_REPLAY     a captured stream (tests/data/bedrock) that FAKE_REPLAY_AGENTS print instead,
                  exiting with FAKE_REPLAY_EXIT (default 1); FAKE_LOG also records the env vars
                  named in FAKE_LOG_ENV
  FAKE_CODEX_EDIT  (codex) a shell script run in the turn's working directory before its reply, with
                  FAKE_TURN (the turn's number in its session) and FAKE_RESUMED set (#17 stage 2);
                  FAKE_CODEX_SLEEP: seconds to sleep after it, before the reply
  FAKE_BROKER_CMD  on a turn whose environment names a command grant (AGENT_BUS_COMMANDS), run
                  this command through the real broker, as agy's agent-bus MCP server would (#17):
                  waited for, its result written to FAKE_BROKER_OUT; else left running
  FAKE_SEARCH      on a turn whose environment names a search grant (AGENT_BUS_SEARCH), search
                  the granted head for this text as agy's agent-bus MCP server would on a
                  search_head call (grep mode), its result appended to FAKE_SEARCH_OUT as a line
Round-1 prompts get a proposal; later prompts agree with the lowest proposal id
mentioned (or object, for `stubborn`).
"""
import json
import os
import re
import sys
import time
import uuid

agent = os.environ["FAKE_AGENT"]
behaviour = os.environ.get("FAKE_BEHAVIOUR", "consensus")
argv = sys.argv[1:]

if argv == ["--version"]:  # agent-bus probes this once per binary (issue #32); not a turn
    print(os.environ.get(f"FAKE_{agent.upper()}_VERSION") or os.environ.get("FAKE_VERSION", f"fake-{agent} 0.0.0"))
    sys.exit(0)

if agent == "codex":
    # Like the real CLI: a quoted key in a -c override names a different server, which
    # then has no transport.
    for i, a in enumerate(argv[:-1]):
        if a == "-c" and argv[i + 1].startswith("mcp_servers.") and '"' in argv[i + 1].split("=", 1)[0]:
            print('Error loading config.toml: invalid transport in `mcp_servers."x"`', file=sys.stderr)
            sys.exit(1)

    rest = list(argv)
    while len(rest) >= 2 and rest[0] in ("-c", "--profile"):
        rest = rest[2:]
    if rest[:2] == ["mcp", "list"]:
        # A CODEX_HOME's own servers, as its config.toml would list them.
        own = os.path.join(os.environ.get("CODEX_HOME", "/nonexistent"), "fake-mcp.json")
        if os.path.exists(own):
            print(open(own).read())
            sys.exit(0)
        print(os.environ.get("FAKE_MCP_LIST") or json.dumps(
            [{"name": "agent-bus", "enabled": True}, {"name": "github", "enabled": True},
             {"name": "off", "enabled": False}]))
        sys.exit(0)

if agent == "copilot" and argv[:2] == ["mcp", "list"]:
    if os.environ.get("FAKE_COPILOT_MCP_FAIL"):
        print("error: could not load MCP configuration", file=sys.stderr)
        sys.exit(1)
    # Like copilot 1.0.108: warnings on stderr, the configuration on stdout.
    print("Warning: timed out checking for the built-in GitHub MCP server, so it is not shown here.", file=sys.stderr)
    print(os.environ.get("FAKE_COPILOT_MCP_LIST") or json.dumps({"mcpServers": {
        "agent-bus": {"type": "local", "command": "agent-bus", "args": ["mcp", "--agent", "copilot"],
                      "enabled": True},
        "computer-use": {"type": "stdio", "command": "computer-use-mcp", "source": "builtin", "enabled": True}}}))
    sys.exit(0)

if behaviour == "hang":
    import time
    time.sleep(60)  # never reads stdin, never writes stdout

# Messages after the first on a stream-json stdin (claude's check-ins, #292), as they arrive.
later_input = []
stream_reader = None
if agent == "antigravity":
    assert argv[argv.index("--input-format") + 1] == "stream-json" and "--print" not in argv
    prompt = json.loads(sys.stdin.read())["message"]["content"]
elif agent == "claude" and "--input-format" in argv and argv[argv.index("--input-format") + 1] == "stream-json":
    import threading

    def answer(req):
        """Claude Code's answers to agent-bus's startup questions (#32, codex-5 on PR #347), as the
        argv sets the session up; FAKE_CLAUDE_HANDSHAKE (JSON: subtype -> fields) replaces them."""
        sub = req["request"]["subtype"]
        val = (lambda f: argv[argv.index(f) + 1] if f in argv[:-1] else None)
        if sub == "initialize":
            body = {"current_permission_mode": val("--permission-mode"),
                    "account": {"subscriptionType": "Claude Max", "apiProvider": "firstParty"}}
        else:
            body = {"mcpServers": [{"name": n, "status": "connected"}
                                   for n in json.loads(val("--mcp-config") or "{}").get("mcpServers", {})]}
        body.update(json.loads(os.environ.get("FAKE_CLAUDE_HANDSHAKE") or "{}").get(sub, {}))
        print(json.dumps({"type": "control_response", "response": {"subtype": "success",
                                                                   "request_id": req["request_id"], "response": body}}),
              flush=True)

    while True:
        first = json.loads(sys.stdin.readline())
        if first.get("type") != "control_request":
            break
        answer(first)
    prompt = first["message"]["content"]

    def read_rest():
        for line in sys.stdin:
            if line.strip():
                later_input.append(json.loads(line)["message"]["content"])
    stream_reader = threading.Thread(target=read_rest, daemon=True)
    stream_reader.start()
else:
    prompt = sys.stdin.read()

log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"agent": agent, "argv": argv, "prompt": prompt, "cwd": os.getcwd(),
                            "cwd_writable": os.access(os.getcwd(), os.W_OK),
                            "peer_env": os.environ.get("AGENT_BUS_PEER"),
                            "codex_home": os.environ.get("CODEX_HOME"),
                            "env": {k: os.environ.get(k) for k in os.environ.get("FAKE_LOG_ENV", "").split(",") if k}})
                + "\n")

if os.environ.get("FAKE_BROKER_CMD") and os.environ.get("AGENT_BUS_COMMANDS"):
    # What agy's agent-bus MCP server does on a run_in_copy call (#17): the real broker, in a
    # process of its own (the server is agy's child, not agy).  FAKE_BROKER_OUT: wait, and write
    # its result there; else leave it running, as a server whose command outlives agy's turn.
    import subprocess
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    code = ("import json, os, sys; from agent_bus import broker\n"
            "try:\n    r = broker.run(broker.load_spec(), os.environ['FAKE_BROKER_CMD'], 30)\n"
            "    out = {'exit_code': r.exit_code, 'timed_out': r.timed_out, 'output': r.output}\n"
            "except broker.SpecError as e:\n    out = {'refused': str(e)}\n"
            "p = os.environ.get('FAKE_BROKER_OUT')\n"
            "if p: open(p, 'w').write(json.dumps(out))\n")
    child = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": src},
                             start_new_session=True, stdin=subprocess.DEVNULL)
    if os.environ.get("FAKE_BROKER_OUT"):
        child.wait()
    else:
        time.sleep(float(os.environ.get("FAKE_BROKER_START_S", "1.5")))  # its command has started

if os.environ.get("FAKE_SEARCH") and os.environ.get("FAKE_SEARCH_OUT"):
    # What agy's agent-bus MCP server does on a search_head call (t-29d3ba), in a process of its
    # own; with no grant in the environment the real tool refuses, and that is written too.
    import subprocess
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    code = ("import json, os; from agent_bus import headsearch\n"
            "r = headsearch.call('grep', os.environ['FAKE_SEARCH'])\n"
            "r['spec'] = os.environ.get(headsearch.SPEC_ENV)\n"
            "open(os.environ['FAKE_SEARCH_OUT'], 'a').write(json.dumps(r) + '\\n')\n")
    subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": src}, stdin=subprocess.DEVNULL)

if os.environ.get("FAKE_PAGE") and os.environ.get("FAKE_PAGE_OUT"):
    # The same for open_page (#462), its fetch replaced: every address answers with one page.
    import subprocess
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    code = ("import json, os; from agent_bus import openpage\n"
            "openpage.fetch = lambda g, url: {'url': url, 'title': '', 'cut': False,\n"
            "    'parts': [{'text': 'PAGE', 'links': []}]}\n"
            "for url in os.environ['FAKE_PAGE'].split():\n"
            "    r = {**openpage.call(url), 'asked': url, 'spec': os.environ.get(openpage.SPEC_ENV)}\n"
            "    open(os.environ['FAKE_PAGE_OUT'], 'a').write(json.dumps(r) + '\\n')\n")
    subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": src}, stdin=subprocess.DEVNULL)

if os.environ.get("FAKE_REPLAY") and agent in os.environ.get("FAKE_REPLAY_AGENTS", "").split(","):
    sys.stdout.write(open(os.environ["FAKE_REPLAY"]).read())
    sys.exit(int(os.environ.get("FAKE_REPLAY_EXIT", "1")))

repair = "Reply again with only" in prompt
# A review pass: a diff, an interdiff, or a same-head pushback (#71).
reviewing = behaviour == "review" or any(k in prompt for k in ("Diff from base to head", "Interdiff",
                                                                 "has not changed the code"))
if "agent-bus debrief of thread" in prompt:
    reply = os.environ.get(f"FAKE_DEBRIEF_{agent.upper()}") or f"{agent} debrief: the prompts were clear."
elif os.environ.get(f"FAKE_REPLY_{agent.upper()}") and not repair:
    reply = os.environ[f"FAKE_REPLY_{agent.upper()}"]
elif os.environ.get(f"FAKE_REPAIR_{agent.upper()}") and repair:
    reply = os.environ[f"FAKE_REPAIR_{agent.upper()}"]
elif behaviour == "nojson" and not repair:
    reply = "Thinking out loud, no JSON."
elif reviewing and agent in os.environ.get("FAKE_APPROVE", "").split(","):
    # Settles the earlier blocking findings the prompt lists by id (#101), as fixed.
    ids = re.findall(r"^- (\S+-\d+) \[(?:high|medium)\]", prompt, re.M)
    reply = "All good.\n" + json.dumps({"verdict": "approve", "summary": "fine", "findings": [],
                                        "earlier": [{"id": i, "status": "fixed"} for i in dict.fromkeys(ids)]})
elif reviewing:
    reply = 'Looks fine.\n{"verdict": "request_changes", "summary": "one bug", "findings": [{"file": "a.txt", "line": 1, "severity": "high", "comment": "typo"}]}'
elif behaviour == "garbage":
    reply = "I refuse to emit JSON."
elif "round 1, which is blind" in prompt:
    reply = f'My view.\n{{"action": "propose", "proposal": "{agent} says use SQLite", "reasons": "simple"}}'
elif "did not end with the JSON" in prompt:
    reply = '{"action": "vote", "on": "P1", "stance": "agree", "reasons": "fine"}'
else:
    ids = sorted(set(re.findall(r"\bP(\d+)\b", prompt)), key=int)
    on = f"P{ids[0]}" if ids else "P1"
    stance = "object" if behaviour == "stubborn" else "agree"
    reply = f'Thoughts.\n{{"action": "vote", "on": "{on}", "stance": "{stance}", "reasons": "{agent} {stance}s"}}'

sid = None
for flag in ("--session-id", "--resume", "--conversation"):
    if flag in argv:
        sid = argv[argv.index(flag) + 1]
if agent == "codex" and "resume" in argv:
    sid = argv[-2]
resumed = sid is not None
if agent == "copilot":  # its first turn names the new session with --session-id
    resumed = "--resume" in argv
sid = sid or str(uuid.uuid4())


def session_turns():
    """This turn's number in its session (from the log), for CLIs that report running totals."""
    if not resumed or not log:
        return 1
    n = 0
    for line in open(log):
        c = json.loads(line)
        if c["agent"] == agent and sid in c["argv"]:
            n += 1
    # The first turn ran without the id in its argv, except copilot's (--session-id).
    return n if agent == "copilot" else 1 + n

# FAKE_COPILOT_MCP_EVENT: the turn's lines are written together at the end, then it waits to
# be stopped, so they are all in the pipe before the adapter reads the first one.
batch = [] if agent == "copilot" and os.environ.get("FAKE_COPILOT_MCP_EVENT") else None


def out(obj):
    if batch is not None:
        batch.append(json.dumps(obj) + "\n")
        return
    print(json.dumps(obj), flush=True)


def claude_init():
    """Claude Code's system/init, as the session's argv sets it up (#32): its permission mode, the
    built-in tools of --tools, and each --mcp-config server, connected, with a run_in_copy tool
    for agent-bus's.  FAKE_CLAUDE_INIT (JSON) replaces fields; FAKE_CLAUDE_NO_INIT leaves it out."""
    if os.environ.get("FAKE_CLAUDE_NO_INIT"):
        return
    def value(flag):
        return argv[argv.index(flag) + 1] if flag in argv[:-1] else None
    tools = [t for t in (value("--tools") or "").split(",") if t]
    servers = []
    if value("--mcp-config"):
        for name in json.loads(value("--mcp-config")).get("mcpServers", {}):
            servers.append({"name": name, "status": "connected"})
            tools.append(f"mcp__{name}__run_in_copy" if name == "agent-bus" else f"mcp__{name}__tool")
    init = {"type": "system", "subtype": "init", "session_id": sid, "permissionMode": value("--permission-mode"),
            "tools": tools, "mcp_servers": servers, "apiKeySource": "none",
            "plugins": [{"name": "cc-plugin-verbs", "path": "builtin", "source": "cc-plugin-verbs@builtin"}]}
    init.update(json.loads(os.environ.get("FAKE_CLAUDE_INIT") or "{}"))
    out(init)


def listed(var):
    return agent in [a for a in os.environ.get(var, "").split(",") if a]


if resumed and listed("FAKE_RESUME_FAILS"):
    if agent == "claude" and os.environ.get("FAKE_RESUME_FAIL_COST"):
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": sid,
             "usage": {"input_tokens": 7, "output_tokens": 1},
             "total_cost_usd": float(os.environ["FAKE_RESUME_FAIL_COST"])})
    print(f"error: no session {sid}", file=sys.stderr)
    sys.exit(1)

if (listed("FAKE_EXHAUSTED") or (listed("FAKE_EXHAUSTED_LATER") and "round 1, which is blind" not in prompt)
        or (listed("FAKE_EXHAUSTED_REPAIR") and repair)):
    if agent == "claude":
        claude_init()
        out({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 4102444800,
                                                              "rateLimitType": "five_hour", "isUsingOverage": False},
             "session_id": sid})
        out({"type": "result", "subtype": "success", "is_error": True,
             "result": "You've hit your limit · resets 3pm", "session_id": sid})
    elif agent == "copilot":
        out({"type": "session.start", "data": {"sessionId": sid, "copilotVersion": "1.0.108"}})
        out({"type": "session.error", "data": {"errorType": "session",
                                               "message": "You've reached your weekly rate limit. Wait, or switch to Auto."}})
        out({"type": "result", "sessionId": sid, "exitCode": 1, "usage": {"premiumRequests": 0}})
    elif agent == "codex":
        out({"type": "thread.started", "thread_id": sid})
        # codex-cli 0.180.0's curly apostrophe (#485).
        out({"type": "error", "message": "You\u2019ve hit your usage limit. Upgrade to Pro or try again in 2 hours 5 minutes."})
        out({"type": "turn.failed", "error": {"message": "You\u2019ve hit your usage limit. Upgrade to Pro or try again in 2 hours 5 minutes."}})
    else:
        out({"event": "init", "conversation_id": sid})
        # Verbatim from agy 1.5.13 (2026-11-22).
        out({"event": "result", "result": {"conversation_id": sid, "status": "ERROR",
                                           "error": "Individual quota reached. Please upgrade your subscription "
                                                    "to increase your limits. Resets in 2h26m14s."}})
    sys.exit(1)

if (behaviour == "silent" or (repair and listed("FAKE_SILENT_REPAIR")) or listed("FAKE_SILENT")
        or (listed("FAKE_SILENT_LATER") and "round 1, which is blind" not in prompt)):
    if agent == "claude":
        claude_init()
    elif agent == "codex":
        out({"type": "thread.started", "thread_id": sid})
    elif agent == "copilot":
        out({"type": "session.start", "data": {"sessionId": sid}})
    else:
        out({"event": "init", "conversation_id": sid})
    if os.environ.get("FAKE_STRAY"):
        print("warning: something unstructured", flush=True)
    sys.exit(0)
if agent == "antigravity" and repair and os.environ.get("FAKE_AGY_DENIED_REPAIR"):
    behaviour = "denied"
if agent == "antigravity" and behaviour in ("denied", "denied_reply", "denied_blank", "unfinished", "toolerror"):
    # The headless denial agy 1.5.13 sends with --sandbox (live probe,
    # 2026-11-23): run_command goes ACTIVE then ERROR, the result is SUCCESS with an empty
    # response and lists denied_actions, exit 0.  Variants: denied_reply also answers from
    # context; denied_blank's response is whitespace only; unfinished leaves the tool with
    # no end state; toolerror has no denial.
    su = lambda **kw: out({"event": "step_update", "step_update": {"conversation_id": sid, **kw}})  # noqa: E731
    tool = {"step_type": "tool", "tool_name": "run_command",
            "tool_info": {"name": "run_command", "parameters": {"CommandLine": "jj log"}}}
    out({"event": "init", "conversation_id": sid, "init": {"permission_mode": "request-review"}})
    su(step_index=0, state="DONE", step_type="user_input")
    su(step_index=1, state="DONE", step_type="agent_response",
       usage={"input_tokens": 12732, "output_tokens": 652, "thinking_tokens": 366, "cache_read_tokens": 0})
    su(step_index=2, state="ACTIVE", **tool)
    if behaviour != "unfinished":
        su(step_index=2, state="ERROR", **tool)
    response = "  \n" if behaviour == "denied_blank" else ""
    if behaviour == "denied_reply":
        response = reply
        su(step_index=3, state="ACTIVE", step_type="agent_response", text_delta=reply)
        su(step_index=3, state="DONE", step_type="agent_response")
    res = {"conversation_id": sid, "status": "SUCCESS", "response": response,
           "usage": {"input_tokens": 12732, "output_tokens": 652, "thinking_tokens": 366, "cache_read_tokens": 0}}
    if behaviour.startswith("denied"):
        res["denied_actions"] = [{"action": "command", "display_name": "Bash"}]
    out({"event": "result", "result": res})
    sys.exit(0)
# FAKE_TOOL_STEPS=N (FAKE_STEP_S apart, default 0.5): N tool calls before the reply, each ending
# in the CLI's own tool-result event, where a "resume" check-in stops the turn (#292).  A claude
# check-in that arrives on stdin is answered with a Progress line after the next tool call, in
# the same turn; a turn resumed with a check-in writes one before its reply, and calls no tools.
checked_in = "agent-bus check-in" in prompt
answered = [0]  # claude check-ins answered in the turn


def tool_steps():
    import time
    for i in range(0 if checked_in else int(os.environ.get("FAKE_TOOL_STEPS", "0"))):
        time.sleep(float(os.environ.get("FAKE_STEP_S", "0.5")))
        if agent == "claude":
            out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": "Read",
                                                               "input": {"file_path": f"f{i}"}}]}, "session_id": sid})
            out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}",
                                                          "content": "x"}]}, "session_id": sid})
            if len(later_input) > answered[0]:
                answered[0] = len(later_input)
                out({"type": "assistant", "message": {"content": [{"type": "text", "text":
                    f"Progress: {i + 1} files read; steered by the check-in"}]}, "session_id": sid})
        elif agent == "codex":
            out({"type": "item.started", "item": {"type": "command_execution", "command": f"cat f{i}"}})
            out({"type": "item.completed", "item": {"type": "command_execution", "command": f"cat f{i}",
                                                    "exit_code": 0, "status": "completed"}})
        else:
            tool = {"step_type": "tool", "tool_name": "read_file", "step_index": 10 + i,
                    "tool_info": {"name": "read_file", "parameters": {"Path": f"f{i}"}}}
            out({"event": "step_update", "step_update": {"conversation_id": sid, "state": "ACTIVE", **tool}})
            out({"event": "step_update", "step_update": {"conversation_id": sid, "state": "DONE", **tool}})
    time.sleep(float(os.environ.get("FAKE_REPLY_DELAY_S", "0")))
    if checked_in:
        note = "Progress: resumed after the check-in; writing the verdict; about 1 minute left"
        if agent == "claude":
            out({"type": "assistant", "message": {"content": [{"type": "text", "text": note}]}, "session_id": sid})
        elif agent == "codex":
            out({"type": "item.completed", "item": {"type": "agent_message", "text": note}})
        else:
            out({"event": "step_update", "step_update": {"conversation_id": sid, "state": "ACTIVE", "step_index": 99,
                                                         "step_type": "agent_response", "text_delta": note}})
            out({"event": "step_update", "step_update": {"conversation_id": sid, "state": "DONE", "step_index": 99,
                                                         "step_type": "agent_response"}})


if behaviour == "newevents":
    out({"type": "brand_new_event"} if agent != "antigravity" else {"event": "brand_new_event"})
    out({"type": "brand_new_event"} if agent != "antigravity" else {"event": "brand_new_event"})

if agent == "claude":
    claude_init()
    tool_steps()
    out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "x"}}]}, "session_id": sid})
    out({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}, "session_id": sid})
    used = float(os.environ.get("FAKE_CLAUDE_USED", "0.5"))
    out({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "resetsAt": 4102444800, "rateLimitType": "five_hour",
        "unifiedWindows": {"five_hour": {"utilization": used, "resetsAt": 4102444800, "status": "allowed"},
                           "seven_day": {"utilization": 0.25, "resetsAt": 4102444800, "status": "allowed"}}},
        "session_id": sid})
    out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": sid,
         "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100,
                   "output_tokens_details": {"thinking_tokens": 3}},
         # The CLI's own cost estimate (#82), as Claude Code 2.1.345 reports it.
         "total_cost_usd": 0.0125, "modelUsage": {"claude-fake": {"costUSD": 0.0125, "provider": "firstParty",
                                                                  "costBasis": "list"}}})
elif agent == "codex":
    out({"type": "thread.started", "thread_id": sid})
    tool_steps()
    if os.environ.get("FAKE_CODEX_EDIT"):  # a writable turn's edits, run in its working directory (#17)
        import subprocess
        subprocess.run(["sh", "-c", os.environ["FAKE_CODEX_EDIT"]], check=False,
                       env={**os.environ, "FAKE_TURN": str(session_turns()), "FAKE_RESUMED": "1" if resumed else ""})
    if os.environ.get("FAKE_CODEX_SLEEP"):  # a turn that outlives its time limit
        import time
        time.sleep(float(os.environ["FAKE_CODEX_SLEEP"]))
    out({"type": "item.started", "item": {"type": "command_execution", "command": "ls"}})
    out({"type": "item.completed", "item": {"type": "agent_message", "text": reply}})
    if os.environ.get("CODEX_HOME"):  # its rollout file, as codex 0.171.0 writes one
        from pathlib import Path
        roll = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T00-00-00-{sid}.jsonl"
        roll.parent.mkdir(parents=True, exist_ok=True)
        real = (Path(__file__).parent / "data" / "rollouts" / "codex-token-count.jsonl").read_text().splitlines()[-1]
        real = json.loads(real)
        real["payload"]["rate_limits"]["primary"]["used_percent"] = float(os.environ.get("FAKE_CODEX_USED", "50"))
        import datetime
        real["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        with open(roll, "a") as f:
            f.write(json.dumps(real) + "\n")
    n = session_turns()  # like codex 0.171.0: the session's running total, cached input included
    out({"type": "turn.completed", "usage": {"input_tokens": 220 * n, "cached_input_tokens": 200 * n,
                                             "output_tokens": 6 * n, "reasoning_output_tokens": 4 * n}})
elif agent == "copilot":
    # The shape of copilot 1.0.108's `-p --output-format json` stream (live probes 2026-11-23).
    out({"type": "session.resume" if resumed else "session.start",
         "data": {"sessionId": sid, "copilotVersion": "1.0.108"} if not resumed else {"eventCount": 16}})
    disabled = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--disable-mcp-server"]
    servers = [{"name": n, "status": "disabled"} for n in disabled]
    servers.append({"name": "github-mcp-server", "status": "disabled" if "--disable-builtin-mcps" in argv
                    else "connected", "source": "builtin"})
    if os.environ.get("FAKE_COPILOT_LIVE_MCP"):
        servers.append({"name": os.environ["FAKE_COPILOT_LIVE_MCP"], "status": "connected"})
    if os.environ.get("FAKE_COPILOT_MCP_EVENT"):
        out({"type": "session.mcp_servers_loaded", "ephemeral": True,
             "data": json.loads(os.environ["FAKE_COPILOT_MCP_EVENT"])})
    else:
        out({"type": "session.mcp_servers_loaded", "ephemeral": True, "data": {"servers": servers}})
    if any(s["status"] != "disabled" for s in servers):
        import time
        time.sleep(30)  # a real turn would go on to run; agent-bus must stop it
    out({"type": "user.message", "data": {"content": prompt}})
    out({"type": "assistant.message", "data": {"content": "", "toolRequests": [{"name": "view", "arguments": {"path": "a.txt"}}]}})
    out({"type": "tool.execution_start", "data": {"toolCallId": "call-1", "toolName": "view",
                                                  "arguments": {"path": "a.txt"}}})
    out({"type": "tool.execution_complete", "data": {"toolCallId": "call-1", "success": True}})
    out({"type": "assistant.message_delta", "ephemeral": True, "data": {"deltaContent": reply[:5]}})
    out({"type": "assistant.message", "data": {"content": reply, "toolRequests": []}})
    n = session_turns()  # like copilot 1.0.108: the session's running total
    out({"type": "session.usage_checkpoint", "data": {"accountingSnapshot": {"modelMetrics": {"gpt-6.2-sol": {
        "usage": {"inputTokens": 330 * n, "outputTokens": 8 * n, "reasoningTokens": 2 * n},
        "tokenDetails": {"input": {"tokenCount": 30 * n}, "cache_read": {"tokenCount": 300 * n},
                         "cache_write": {"tokenCount": 0}, "output": {"tokenCount": 8 * n}}}}}}})
    out({"type": "result", "sessionId": sid, "exitCode": 0, "usage": {"premiumRequests": n}})
    if batch is not None:
        sys.stdout.write("".join(batch))
        sys.stdout.flush()
        import time
        time.sleep(30)  # agent-bus must stop it
else:
    out({"event": "init", "conversation_id": sid})
    tool_steps()
    out({"event": "step_update", "step_update": {"conversation_id": sid, "state": "ACTIVE", "step_type": "agent_response", "text_delta": reply}})
    step = {"input_tokens": 30, "output_tokens": 7, "thinking_tokens": 5, "cache_read_tokens": 0}
    out({"event": "step_update", "step_update": {"conversation_id": sid, "state": "DONE", "step_type": "agent_response",
                                                 "usage": step}})
    n = session_turns()  # like agy 1.5.13: result.usage is the conversation's running total
    out({"event": "result", "result": {"conversation_id": sid, "status": "SUCCESS", "response": reply,
                                       "num_turns": n, "usage": {k: v * n for k, v in step.items()}}})

if stream_reader is not None:  # like claude with a stream-json stdin: it exits once its stdin ends
    stream_reader.join(30)
    if len(later_input) > answered[0]:
        # A check-in that came too late for this turn: Claude Code runs it as a turn of its own
        # (FAKE_LATE_EXIT: one that fails at once).
        if os.environ.get("FAKE_LATE_EXIT"):
            print("error: the second turn failed", file=sys.stderr)
            sys.exit(int(os.environ["FAKE_LATE_EXIT"]))
        import time
        time.sleep(10)
        out({"type": "result", "subtype": "success", "is_error": False, "result": "SECOND TURN", "session_id": sid})
