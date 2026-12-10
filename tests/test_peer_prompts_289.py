"""#289: a stop rule for web lookups that don't resolve, the filesystem-step walk on a first
pass, why `rm -f` is refused in a review's writable copy, and host facts as evidence."""
import asyncio
import re
from pathlib import Path

from agent_bus import mcp_server, prompts
from agent_bus.db import HUMAN
from agent_bus.service import Service

from test_review_rounds import calls, git_repo, run_job

ROOT = Path(__file__).resolve().parent.parent


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_a_first_review_pass_has_the_lookup_stop_rule_and_the_filesystem_walk(env, no_spawn):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    head = commit("rotated\n")
    tid = Service(bus, HUMAN).request_review("antigravity", str(repo), base, head)["thread"]["id"]
    run_job(bus, tid)
    prompt = flat(next(c["prompt"] for c in calls(env) if c["agent"] == "antigravity"))
    rules = prompt[prompt.index("Rules:"):prompt.index("Repository:")]
    assert ("If a few web searches don't turn up a primary source for a fact (documentation, source code, a "
            "spec), stop searching: state it as an unverified assumption, or ask about it in a low finding, and "
            "go on with the review. Don't hold your verdict on it.") in rules
    assert ("For code that changes state on disk (a rotation or cleanup script, a migration), take each "
            "filesystem step in turn and ask what the next run sees if the process stops right after it.") in prompt


def test_a_discussion_round_has_the_lookup_stop_rule(env, no_spawn):
    bus = env["bus"]
    tid = Service(bus, HUMAN).start_discussion("Which default?", peers=["codex"])["thread"]["id"]
    run_job(bus, tid)
    prompt = flat(calls(env)[0]["prompt"])
    assert ("stop searching: state it as an unverified assumption and go on with your answer."
            in prompt[prompt.index("Rules:"):])


def test_the_commands_note_says_rm_f_may_be_refused_and_nothing_needs_cleaning_up():
    note = flat(prompts.PEER_COMMANDS)
    assert ("It is your working directory, deleted when the pass ends;" in note
            and "Your harness may refuse `rm -f` style commands even here (Codex's own command policy "
            "does); there is no need to clean up.") in note


def test_request_authors_are_told_to_put_host_facts_in_evidence(env):
    skill = flat((ROOT / "skills" / "agent-bus" / "SKILL.md").read_text())
    assert "Host facts go in `evidence` too, as command plus output." in skill
    assert "what a built binary defaults to, a unit's effective hardening or the kernel config" in skill
    tools = asyncio.run(mcp_server.build("claude", bus=env["bus"]).list_tools())
    doc = flat(next(t.description for t in tools if t.name == "request_review"))
    assert ("Host facts a reviewer can't check without a shell (what a built binary defaults to, a unit's "
            "effective hardening, kernel config) belong in `evidence` as the command plus its output.") in doc
