# Mid-turn check-ins: what each peer CLI supports (#292)

A review pass gets a check-in at 50% and 80% of its time limit: the time left, a request for a
one-line `Progress:` note, and a nudge to stop a lookup that a few searches haven't settled
(`prompts.CHECKIN`). How the check-in reaches the turn depends on what the CLI can do in the mode
agent-bus runs it. These are the live probes that decided it.

## The probe

[`docs/probes/checkin_probe.py`](probes/checkin_probe.py) gives the CLI a small task in a new
scratch directory: read six files, one tool call each (each holds a random word), then reply with
the words. After the second read it sends a check-in that asks for a `Progress:` line now and a
`CHECKIN-SEEN` line at the end of the reply. Read-only tools and `AGENT_BUS_PEER=1`; no MCP servers (claude: `--strict-mcp-config`; codex: every listed server switched off; agy: the probe refuses to run while a server other than agent-bus is configured).

```sh
python3 docs/probes/checkin_probe.py claude steer      # stream-json stdin, mid-turn
python3 docs/probes/checkin_probe.py claude resume     # stop after a tool call, --resume
python3 docs/probes/checkin_probe.py codex steer       # app server turn/steer
python3 docs/probes/checkin_probe.py codex queue       # `codex queue` against a running exec
python3 docs/probes/checkin_probe.py codex resume      # stop, `codex exec resume`
python3 docs/probes/checkin_probe.py agy steer         # stream-json stdin
python3 docs/probes/checkin_probe.py agy resume        # stop, --conversation
```

Each run is paid (one short model turn, two for `resume`); add `--keep` to keep the scratch
directory and its `events.jsonl`. The summary says whether the reply has every word (the session
kept its context), the marker, when the `Progress:` line came (`progress_phase`: `turn1` is the
running turn, `turn2` a turn of its own after it, `resumed` the resumed session) and whether a tool
call followed it (`acted_mid_turn`). Rerun it after a CLI upgrade and compare with the table below.

## Results (2026-12-07)

Default models, one run each.

| CLI | Steering (message while the turn runs) | Interrupt and resume |
| --- | --- | --- |
| Claude Code 2.1.337 (`claude -p --input-format stream-json`) | **Works.** Sent after the 2nd read, it reached the model after the 3rd tool result, in the same turn: `Progress: read f1–f3; f4–f6 left to read; about 3 minutes left`, then the last three reads and `CHECKIN-SEEN`. One `result`. No echo of the user message on stdout. | Works. Stopped (SIGTERM to the group) after the 2nd tool result, `--resume`d: no re-reads, the right words. First event 0.3 s after launch, the Progress line 2.7 s after. The resumed turn: 30k cache-read input, 0.7k cache write, about $0.06. |
| Codex 0.174.0, `codex exec` (what agent-bus runs) | **No.** `exec` reads its prompt from stdin to EOF. `codex queue --thread <id>` exited 0 ("Queued message … for thread …"), but the running `exec` never saw it: no Progress line, no marker. | Works. Stopped after the 2nd command's `item.completed`, `exec resume`d: it said f1 was read and ran f2 again (the stop lost the last command's result), then went on; right words and marker. First event 0.1 s after launch, the Progress line 3.4 s after. A resume sends the whole session again, mostly cached (the session's running total after it: 122k input, 103k of it cached). |
| Codex 0.174.0, `codex app-server` | **Works.** `turn/steer` (with `expectedTurnId`) after the 2nd command: the user message showed as an item in the running turn, and the next item was `Progress: Read f1.txt and started reading f2.txt; …`, then the other four reads and the marker. One `turn/completed`. | (not probed: agent-bus doesn't drive codex through the app server) |
| Antigravity 1.5.21 (`agy --input-format stream-json`; a message is `{"event": "user", "message": {"content": …}}`) | **No.** The running turn finished without seeing it (all six reads, the words, no marker); the check-in then ran as a turn of its own (`Progress: read f1.txt through f6.txt; nothing left`). | Works. Stopped after the 2nd `read_file` step, resumed with `--conversation`: no re-reads, right words and marker. First event 1.6 s after launch, the Progress line 7.8 s after. The resumed turn: 25.8k input, 63.8k cache read (about what a new turn costs). |
| Copilot CLI | not installed on the probe machine: not probed | not probed |

The whole probe set cost well under a dollar.

Then once each through agent-bus's own adapters (`Adapter.run` with a check-in at 4–8% of a
150-second limit, eight files): Claude Code got it mid-turn (sent at 6.5 s, the Progress line at
9.5 s after the next read, one CLI run); Codex was stopped after its 3rd command and resumed (the
Progress line 3 s later; it ran the 3rd command again); Antigravity was stopped after its 3rd
read and resumed (the Progress line 19 s later, no re-reads). All three gave every word.

## What agent-bus does with it

- **Claude Code: steer.** A review pass with check-ins takes its prompt as a stream-json message
  (`--input-format stream-json`) and keeps stdin open; at 50% and 80% the worker writes the
  check-in there, and the model sees it after its next tool call. At the turn's `result` agent-bus
  closes stdin. A check-in that came too late for the turn (no tool call after it) would run as a
  turn of its own once stdin ends, so the CLI gets a few seconds to exit and is stopped if it
  doesn't; nothing after the result counts.
- **Codex and Antigravity: interrupt and resume.** At 50% and 80% the check-in waits for the end
  of the next tool call in the stream; agent-bus then stops the CLI and resumes the same session
  with the check-in as its prompt, inside the pass's original time limit. The check-in says the
  turn was paused and to run its last tool call again if its result is missing (Codex lost it in
  the probe). A turn that makes no tool call after a check-in falls due (it is writing its reply,
  or a single command runs on) isn't stopped. Codex's app server could steer, but agent-bus runs
  `codex exec`, and its isolation (#17, #54, #98) was checked for that; switching was left out.
- **Copilot: none.** The review prompt's clock and the wrap-up turn after a timeout (#289) still
  apply, as they do on every CLI.
- No check-in with less than a minute left: the wrap-up turn covers a pass that runs out.

Check-ins go to review passes only: never a discussion's turns (round 1 is blind, and discussions
keep no progress notes), a debrief, or a repair or wrap-up turn. The reply's `Progress:` line is a
`progress_note` like any other (#289), shown fenced as `peer_data` in `wait` and
`agent-bus stream --kinds progress`; each check-in is a `checkin` event in `tail`.

## A wrap-up turn for discussions?

Not added. In the bus database on the dev machine (2026-12-07), none of 236 discussion turns had
timed out, against 10 of 973 review turns (7 antigravity, 3 codex). A discussion turn reads little
and writes a proposal or a vote. One that times out after writing something already gets a repair
turn in the same session that asks for just the move (`prompts.REPAIR`, `REPAIR_BLIND`), which is
most of what a wrap-up would do; one that wrote nothing is reported on the thread, and the
discussion's rounds and deadline carry on without it. A wrap-up there would spend a turn per peer
against the discussion's deadline for a failure that hasn't happened, so it waits until one does.
