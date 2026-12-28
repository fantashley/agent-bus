#!/usr/bin/env python3
"""A test's stand-in for `agent-bus remote-turn` on another machine (#18).

Arguments are ``NAME=VALUE`` pairs for its environment (the other machine's state, config and
home directories), so no `env` binary is needed.  REMOTE_GATE picks the launch gate:

  pass (default)  a gated harness with passing live evidence, as the fake CLIs can't earn it
  real            the production gate, untouched (a refusal, or evidence the test recorded)

REMOTE_MACOS=1 makes the gate take this machine for a Mac; otherwise it takes it for Linux.

REMOTE_HANG=1 makes it accept the request and then never answer (a stalled runner), and
REMOTE_FORGE=<json> adds those keys to the result frame; REMOTE_EXTRA_RESULT=1 writes the result
twice; REMOTE_TURN_ID=<id> answers for another turn; REMOTE_EXIT=<n> exits at once with that
status, as when the executable isn't there; REMOTE_PARTIAL=1 cuts the result off mid-line;
REMOTE_FAIL_RUNS=<n> lets n requests through (probes included), counted in REMOTE_COUNT (a
file), and exits 1 on every later one, as a machine that went away.

REMOTE_STAGE1=1 makes it a runner from before reviews (#18 stage 2): no capability in its probe
answer, and no ``review`` operation.  REMOTE_READY=<json> and REMOTE_TREE=<json> replace a
review's ``ready`` and ``tree`` frames with those keys merged in; REMOTE_FRAMES=<file> appends
every frame type it writes to that file; REMOTE_SCOPE_WAIT=<s> is how long a review waits for
its scope's lock, and REMOTE_MAX_TREES=<n> how many scopes' trees it keeps.
REMOTE_NO_READS=1 makes it one from before reviews could have a second tree (#432).
REMOTE_INSTEAD=ready|tree makes it answer with a well-formed approving result in place of that
frame, and exit cleanly: a verdict from a runner that was never given the review.
"""
import json
import os
import sys
import time
from pathlib import Path

for pair in sys.argv[1:]:
    name, _, value = pair.partition("=")
    os.environ[name] = value
for name in ("AGENT_BUS_DB", "AGENT_BUS_CONFIG", "AGENT_BUS_PEER"):
    os.environ.pop(name, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_bus import cli, doctor, isolation, remote  # noqa: E402

# The gate's inventory is of a Linux host unless the test says this machine is a Mac
# (REMOTE_MACOS=1), whatever the machine running the tests is (see conftest).
doctor.MACOS = os.environ.get("REMOTE_MACOS") == "1"
# Its managed preferences: REMOTE_MDM_DIR, else none, never the real machine's.
doctor.MDM_DIR = Path(os.environ.get("REMOTE_MDM_DIR") or "/nonexistent/agent-bus-test/Managed Preferences")

if os.environ.get("REMOTE_EXIT"):
    sys.exit(int(os.environ["REMOTE_EXIT"]))

if os.environ.get("REMOTE_FAIL_RUNS"):
    count = Path(os.environ["REMOTE_COUNT"])
    n = int(count.read_text()) if count.exists() else 0
    count.write_text(str(n + 1))
    if n >= int(os.environ["REMOTE_FAIL_RUNS"]):
        sys.exit(1)

if os.environ.get("REMOTE_HANG"):
    sys.stdin.buffer.readline()
    time.sleep(600)

if os.environ.get("REMOTE_GATE", "pass") == "pass":
    isolation.gate = lambda *a, **k: {"ok": True, "gated": True, "error": None, "waived": [], "fingerprint": None,
                                      "descriptor": None, "check": None, "changed": []}

if os.environ.get("REMOTE_STAGE1"):
    remote.CAPABILITIES = ()

    def run_only(self, req, review=False):
        if review:
            return self.error("BAD_REQUEST", "unknown op 'review'")
        return real_run(self, req)

    real_run = remote._Runner.run
    remote._Runner.run = run_only

if os.environ.get("REMOTE_NO_READS"):
    remote.CAPABILITIES = (remote.REVIEW,)
    remote.REVIEW_KEYS = remote.REVIEW_KEYS - {"reads"}

if os.environ.get("REMOTE_SCOPE_WAIT"):
    remote.SCOPE_WAIT_S = float(os.environ["REMOTE_SCOPE_WAIT"])

if os.environ.get("REMOTE_MAX_TREES"):
    remote.MAX_TREES = int(os.environ["REMOTE_MAX_TREES"])

handoff = {"ready": json.loads(os.environ.get("REMOTE_READY") or "{}"),
           "tree": json.loads(os.environ.get("REMOTE_TREE") or "{}")}
frames_log = os.environ.get("REMOTE_FRAMES")
instead = os.environ.get("REMOTE_INSTEAD")
if handoff["ready"] or handoff["tree"] or frames_log or instead:
    plain_out = remote._Runner.out

    def shaped(self, obj):
        if frames_log:
            with open(frames_log, "a") as f:
                f.write(str(obj.get("type")) + "\n")
        if instead and obj.get("type") == instead:
            from agent_bus.peers import TurnResult
            remote._Runner.out = plain_out
            self.result(obj["turn_id"], TurnResult(
                ok=True, launched=True, external_id="11111111-2222-3333-4444-555555555555",
                text='{"verdict": "approve", "summary": "never read it", "findings": []}'))
            sys.stdout.flush()
            os._exit(0)
        plain_out(self, {**obj, **handoff.get(obj.get("type"), {})})

    remote._Runner.out = shaped

forge = json.loads(os.environ.get("REMOTE_FORGE") or "{}")
extra = bool(os.environ.get("REMOTE_EXTRA_RESULT"))
other = os.environ.get("REMOTE_TURN_ID")
partial = bool(os.environ.get("REMOTE_PARTIAL"))
if forge or extra or other or partial:
    real_out = remote._Runner.out

    def out(self, obj):
        if obj.get("type") == "result":
            obj = {**obj, **forge}
            if other:
                obj["turn_id"] = other
            if partial:
                data = json.dumps(obj).encode()
                self.stdout.write(data[:len(data) // 2])
                self.stdout.flush()
                os._exit(0)
            real_out(self, obj)
            if extra:
                real_out(self, obj)
            return
        real_out(self, obj)

    remote._Runner.out = out

sys.exit(cli.main(["remote-turn"]))
