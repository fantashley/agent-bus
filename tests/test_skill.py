"""The agent-bus skill (skills/agent-bus/SKILL.md) is the one how-to agents get: it must
cover every MCP tool and every error code an agent can be handed (#107)."""

import asyncio
import re
from pathlib import Path

import pytest
import yaml

from agent_bus import mcp_server, unvotable

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "agent-bus" / "SKILL.md"
SRC = ROOT / "src" / "agent_bus"
# Raised only inside the worker, never returned to an agent's tool call.
# Never returned to an agent the skill is for: the worker's own, and those of run_in_copy, a tool
# only a headless reviewer's MCP server registers (#17), which doesn't read the skill.
INTERNAL = {"LEASE_LOST", "NO_SUCH_JOB", "COMMANDS_UNAVAILABLE", "COMMANDS_FAILED",
            # search_head's, likewise the only tool of a headless reviewer's server (t-29d3ba).
            "SEARCH_UNAVAILABLE", "SEARCH_REFUSED", "PAGE_UNAVAILABLE", "PAGE_REFUSED",
            # The writable-participant substrate's (#17 stage 2): no agent tool reaches it yet.  Move
            # each to the skill's table when a tool can return it (agent-started changes).
            "COMMIT_FAILED", "REF_CONFLICT", "SNAPSHOT_INCOMPLETE", "UNSUPPORTED_VCS", "WORKSPACE_GONE",
            "WORKSPACE_REFUSED",
            # Codex writable turns (#17 stage 2): only the human's `agent-bus change` commands and the
            # change job return these (agents can't start or revise a change until agent-started
            # changes come).
            "CANCELLED", "CGROUP_UNAVAILABLE", "PEER_WRITES_OFF", "PEER_WRITE_UNSUPPORTED"}


def skill_text() -> str:
    return SKILL.read_text()


def frontmatter(text: str) -> dict[str, str]:
    """The frontmatter as a real YAML parser reads it (#161): a hand-rolled split passed
    invalid YAML."""
    assert text.startswith("---\n"), "SKILL.md must start with YAML frontmatter"
    block = text[4:text.index("\n---\n", 4)]
    meta = yaml.safe_load(block)
    assert isinstance(meta, dict) and all(isinstance(v, str) for v in meta.values()), meta
    return meta


def test_frontmatter_names_the_skill_and_says_when_to_load_it():
    meta = frontmatter(skill_text())
    assert meta["name"] == "agent-bus"
    desc = meta["description"]
    # Clients cap descriptions at 1024 characters (the Agent Skills format).
    assert len(desc) <= 1024
    for trigger in ("start_discussion", "request_review", "debrief", "peer_data"):
        assert trigger in desc
    # Codex shows descriptions with its higher-priority instructions, so the description itself
    # keeps headless peers out (#156).
    assert "Not for a headless agent-bus peer" in desc
    # Some clients read the frontmatter line by line, not as YAML: one plain "key: value"
    # line per key, its value exactly what YAML parses.
    lines = skill_text().split("\n---\n", 1)[0].splitlines()[1:]
    assert dict(line.split(": ", 1) for line in lines) == meta


def test_frontmatter_check_rejects_invalid_yaml():
    for bad in ("---\nname: x\ndescription: a: b\n---\n", "---\nname: [x\n---\n"):
        with pytest.raises(yaml.YAMLError):
            frontmatter(bad)


def test_skill_mentions_every_mcp_tool(env):
    server = mcp_server.build("claude", bus=env["bus"])
    tools = [t.name for t in asyncio.run(server.list_tools())]
    assert "request_review" in tools
    text = skill_text()
    missing = [t for t in tools if f"`{t}`" not in text]
    assert not missing, f"SKILL.md doesn't mention {missing}"


def error_codes() -> set[str]:
    codes = set(unvotable.CODES.values()) | {"PEERS_CANNOT_VOTE", "DEBRIEF_UNAVAILABLE"}
    for path in SRC.glob("*.py"):
        src = path.read_text()
        codes |= set(re.findall(r'BusError\(\s*"([A-Z][A-Z_]+)"', src))
        codes |= set(re.findall(r'why = \("([A-Z][A-Z_]+)"', src))
        codes |= set(re.findall(r'"error": "([A-Z][A-Z_]+)"', src))
    return codes - INTERNAL


def test_skill_covers_every_error_code():
    codes = error_codes()
    assert {"THREAD_LIMIT_REACHED", "REVIEW_LIMIT_REACHED", "USAGE_EXHAUSTED", "AUTH_REQUIRED",
            "NO_SESSION", "PEER_READ_ONLY", "BAD_REQUEST"} <= codes
    rows = {m.group(1) for m in re.finditer(r"^\| `([A-Z][A-Z_]+)` \|", skill_text(), re.M)}
    assert not codes - rows, f"SKILL.md's error table is missing {sorted(codes - rows)}"
    assert not rows - codes, f"SKILL.md lists codes the code never returns: {sorted(rows - codes)}"


def test_skill_has_the_initiator_guidance():
    text = skill_text()
    for phrase in ("Round 1 is blind", "reasons=", "prev_head_commit_id", "reviewers=[",
                   "acceptance criteria", "`testing`", "Paste evidence", "Name the files to read",
                   "Keep the requested output short", "DEADLINE_REACHED", "headless agent-bus peer",
                   "caveats=", "codex-1"):
        assert phrase in text, phrase


def test_mcp_instructions_keep_the_core_rules():
    text = mcp_server.INSTRUCTIONS
    for phrase in ("peer_data", "headless peer", "must not call agent-bus tools", "start_discussion",
                   "request_review", "debrief", "Don't ping-pong", "THREAD_LIMIT_REACHED",
                   "REVIEW_LIMIT_REACHED", "stop and tell the user", "`agent-bus` skill"):
        assert phrase in text, phrase


def test_skill_explains_every_next_action_a_review_wait_returns():
    """#117: every wait on a review thread carries `review` and `next_action`; the skill
    says so and names each kind of hint the service gives."""
    import inspect

    from agent_bus import service
    text = skill_text()
    assert "Every `wait` on a review thread" in text and "`next_action`" in text
    assert "has no `review` object" not in text  # the old caveat no longer holds
    kinds = set(re.findall(r'"(wait|fix|done|stop):', inspect.getsource(service.review_next_action)))
    assert kinds == {"wait", "fix", "done", "stop"}
    for k in kinds:
        assert f"`{k}: ...`" in text, k


def test_skill_signatures_name_every_mcp_parameter(env):
    """The skill's signatures for the two initiating tools name each of their MCP parameters,
    so a new one (such as `evidence`, #114) can't go undocumented."""
    server = mcp_server.build("claude", bus=env["bus"])
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    text = skill_text()
    for name in ("start_discussion", "request_review"):
        start = text.index(f"`{name}(")
        sig = text[start:text.index(")`", start)]
        params = set(tools[name].input_schema["properties"])
        assert "evidence" in params
        missing = [p for p in params if not re.search(rf"\b{p}\b", sig)]
        assert not missing, f"SKILL.md's {name} signature doesn't name {missing}"


def test_skill_says_when_to_use_evidence_rather_than_focus():
    text = skill_text()
    for phrase in ("`evidence` vs `focus`", "fenced as data", "replaces it"):
        assert phrase in text, phrase
