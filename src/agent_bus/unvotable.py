"""Headless discussion peers that can no longer vote (issues #39 and #40).

A peer can't take another turn in a discussion, until something outside it changes, when:

- ``quota``: its agent is out of usage (see quota.py; the block is shared and expires), or
- ``auth``: its CLI couldn't load or refresh its credentials (#36): a block like ``quota``'s,
  but one that lasts until the human signs it in again and retries, and never auto-resumes, or
- ``config``: its model provider refused the model or region it asked for (#36), recorded like
  ``format`` drift, or
- ``format``: its CLI exited normally with output agent-bus can't use (PEER_FORMAT_CHANGED).
  That is recorded per discussion and lasts until `agent-bus resume` clears it, or
- ``remote``: it runs on another machine, and its turn there gave no acceptable result (#18,
  REMOTE_UNREACHABLE), recorded like ``format`` drift.

Either way its recorded proposals and votes stand, and the same rules decide what the rest of
the discussion can still do (first agreed for quota on agent-bus thread t-3e260b, P4, and
extended to format drift on t-606fcd, P4).  Ordinary or transient turn failures, including a
turn the CLI stopped partway through (PEER_TURN_INCOMPLETE), are not covered: those peers are
asked again.

Shared by the service (admission) and the worker (rounds).  Each reason is a dict with
``why`` ("quota", "auth" or "format") and the block or drift row it came from.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import config as cfg
from .db import resume_call
from . import quota

CODES = {"quota": "USAGE_EXHAUSTED", "auth": "AUTH_REQUIRED", "format": "PEER_FORMAT_CHANGED",
         "config": "PEER_MISCONFIGURED", "remote": "REMOTE_UNREACHABLE"}
# A peer_drift row with this version records a model or region its provider refused (#36),
# kept like format drift: per discussion, until `agent-bus resume`.
CONFIG_MARK = "(misconfigured)"
# And one with this version, a peer on another machine whose turn gave no acceptable result
# (#18, REMOTE_UNREACHABLE): its turn isn't replayed by itself, so it stays out of the
# discussion's rounds until `agent-bus resume`, which asks its host again first.
REMOTE_MARK = "(unreachable)"


def _why(version: str) -> str:
    return {CONFIG_MARK: "config", REMOTE_MARK: "remote"}.get(version, "format")


def peers(bus, config: cfg.Config, t: dict) -> dict[str, dict]:
    """{peer: reason} for this discussion's headless peers that can't vote again.  Out of
    usage wins over format drift: it says when the peer may be back."""
    out = {p: {"why": _why(d["version"]), **d}
           for p, d in bus.peer_drift(t["id"]).items() if p in t["participants"] and p != t["initiator"]}
    out.update({p: {"why": "auth" if quota.is_auth(b) else "quota", "block": b}
                for p, b in quota.blocked_peers(bus, config, t).items()})
    return out


@dataclass
class Standing:
    """What the peers that can't vote again leave possible, from one read."""
    stuck: dict[str, dict]       # {peer: reason}
    stalemate: bool              # no path to unanimity while they're stuck
    everyone: bool               # no headless peer can take another turn
    backs: str | None            # the one proposal every stuck peer agrees with, if any


def assess(bus, config: cfg.Config, t: dict) -> Standing:
    """Stalemate: a peer that can't vote again backs nothing, or such peers back different
    proposals.  One that already agrees with something the others can still converge on
    doesn't stop the discussion.  When no headless peer can move but it isn't a stalemate,
    another round can't change anything, yet the initiator can still settle it by voting
    on the proposal they all back (issue #39)."""
    if t["status"] != "open":
        return Standing({}, False, False, None)
    stuck = peers(bus, config, t)
    if not stuck:
        return Standing({}, False, False, None)
    st = bus.standings(t["id"])
    backed = {st.get(p, {}).get("proposal_id") if st.get(p, {}).get("stance") == "agree" else None
              for p in stuck}
    stalemate = None in backed or len(backed) > 1
    headless = [p for p in t["participants"] if p != t["initiator"]]
    return Standing(stuck, stalemate, all(p in stuck for p in headless),
                    None if stalemate else next(iter(backed)))


def stalemate(bus, config: cfg.Config, t: dict) -> dict[str, dict]:
    """The peers that leave no path to unanimity ({} if there is still one), so a caller
    can decide and explain from the same snapshot."""
    s = assess(bus, config, t)
    return s.stuck if s.stalemate else {}


def code(stuck: dict[str, dict]) -> str:
    """The error code for refusing a request because of ``stuck``: USAGE_EXHAUSTED or
    PEER_FORMAT_CHANGED when there is one reason, PEERS_CANNOT_VOTE when they're mixed."""
    whys = {r["why"] for r in stuck.values()}
    return CODES[whys.pop()] if len(whys) == 1 else "PEERS_CANNOT_VOTE"


def describe(peer: str, reason: dict, thread: str, config: cfg.Config | None = None, who: str | None = None) -> str:
    """Fixed wording, plus the CLI version the drift notice also names.  ``who`` reads it (see
    db.resume_call)."""
    how = resume_call(thread, who)
    if reason["why"] in ("quota", "auth"):
        return quota.message(peer, "peer", reason["block"], config)
    if reason["why"] == "config":
        return (f"peer {peer}'s model provider refused its model or region. Fix its configuration, then "
                f"{how}; a model set for this thread only stays with it, so for that cancel "
                "the thread and start a new one with a corrected model.")
    if reason["why"] == "remote":
        return (f"peer {peer}'s machine gave no result for its turn (REMOTE_UNREACHABLE). Once it can be "
                f"reached, {how}.")
    return (f"peer {peer} ({reason['version']}) exited normally {reason['reason']}, so its output format has "
            f"probably changed. Once it's fixed, {how}.")


def explain(stuck: dict[str, dict], thread: str, config: cfg.Config | None = None, who: str | None = None) -> str:
    return " ".join(describe(p, r, thread, config, who) for p, r in stuck.items())
