"""#402: a single-reviewer follow-up never guesses between several reviews of the same head.
It takes `thread` naming the review to continue (with the several-reviewer path's checks),
and without one, two reviews that could take it, or a newer finished one, are REVIEW_AMBIGUOUS."""
import pytest

from agent_bus.db import HUMAN, BusError
from agent_bus.service import Service

from test_review_rounds import git_repo, run_job


def two_reviews(env, monkeypatch, finish_newer):
    """An older review approved at H, and a newer one of H (another label) that asked for changes,
    finished with finish_review when ``finish_newer``."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    mid = commit("zero\n")
    h = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    old = claude.request_review("codex", str(repo), base, h, change_id="first")["thread"]["id"]
    run_job(bus, old)
    assert bus.thread(old)["status"] == "resolved"
    monkeypatch.delenv("FAKE_APPROVE")
    # Another base: the same base..head would be a repeat of the first, whatever its label.
    new = claude.request_review("codex", str(repo), mid, h, change_id="second")["thread"]["id"]
    assert new != old
    run_job(bus, new)  # changes requested
    if finish_newer:
        claude.finish_review(new, "enough for now")
    return claude, bus, repo, base, commit, h, old, new


def test_a_newer_finished_review_of_the_head_makes_the_follow_up_ambiguous(env, no_spawn, monkeypatch):
    """The reported case: the follow-up used to land silently on the older approved review."""
    claude, bus, repo, base, commit, h, old, new = two_reviews(env, monkeypatch, finish_newer=True)
    h2 = commit("two\n")
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h)
    assert e.value.code == "REVIEW_AMBIGUOUS"
    assert old in e.value.message and f"{new} (finished)" in e.value.message and "pass `thread`" in e.value.message
    assert len(bus.jobs(old)) == 1 and len(bus.jobs(new)) == 1  # nothing ran
    # Naming the finished one is refused as closed; naming the older one continues it.
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, thread=new)
    assert e.value.code == "THREAD_CLOSED"
    res = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, thread=old)
    assert res["thread"]["id"] == old and res["job"]["status"] == "queued"
    t = bus.thread(old)
    assert t["refs"]["head_commit_id"] == h2 and t["refs"]["follow_ups"] == 1
    # The exact repeat stays idempotent, with `thread` or without.
    for extra in ({"thread": old}, {}):
        again = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, **extra)
        assert again["thread"]["id"] == old and again["job"]["id"] == res["job"]["id"]
    assert len(bus.jobs(old)) == 2


def test_the_finished_reviews_label_starts_a_new_review(env, no_spawn, monkeypatch):
    """A change_id only the finished review has picks it, and a finished review takes no follow-up."""
    claude, bus, repo, base, commit, h, old, new = two_reviews(env, monkeypatch, finish_newer=True)
    h2 = commit("two\n")
    res = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, change_id="second")
    assert res["thread"]["id"] not in (old, new)
    assert len(bus.jobs(old)) == 1


def test_an_older_finished_review_is_history(env, no_spawn, monkeypatch):
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    done = claude.request_review("codex", str(repo), base, h)["thread"]["id"]
    run_job(bus, done)
    claude.finish_review(done, "moved on")
    live = claude.request_review("codex", str(repo), base, h)["thread"]["id"]  # a finished one isn't repeated
    assert live != done
    run_job(bus, live)
    h2 = commit("two\n")
    res = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h)
    assert res["thread"]["id"] == live


def test_two_open_reviews_of_the_head_need_thread_or_a_label(env, no_spawn, monkeypatch):
    claude, bus, repo, base, commit, h, old, new = two_reviews(env, monkeypatch, finish_newer=False)
    h2 = commit("two\n")
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h)
    assert e.value.code == "REVIEW_AMBIGUOUS" and old in e.value.message and new in e.value.message
    assert "(finished)" not in e.value.message
    # The label settles it.
    res = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, change_id="second")
    assert res["thread"]["id"] == new and len(bus.jobs(old)) == 1
    run_job(bus, new)
    # So does `thread`, for the other one.
    h3 = commit("three\n")
    res = claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h, thread=old)
    assert res["thread"]["id"] == old and bus.thread(old)["refs"]["head_commit_id"] == h3


def test_thread_is_checked_like_the_several_reviewer_path(env, no_spawn, monkeypatch):
    claude, bus, repo, base, commit, h, old, new = two_reviews(env, monkeypatch, finish_newer=False)
    h2 = commit("two\n")
    # Moved past prev_head: stale; never at it: stale too.
    claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, thread=old)
    run_job(bus, old)
    h3 = commit("three\n")
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h, thread=old)
    assert e.value.code == "REVIEW_STALE" and h2[:12] in e.value.message
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h2, thread=new)
    assert e.value.code == "REVIEW_STALE" and "never been at head" in e.value.message
    # Another reviewer's review, or another agent's, isn't yours to continue.
    with pytest.raises(ValueError, match=f"{old} is not your review of this repo by antigravity"):
        claude.request_review("antigravity", str(repo), base, h3, prev_head_commit_id=h2, thread=old)
    codex = Service(bus, "codex", bus.register_session("codex"))
    with pytest.raises(ValueError, match="is not your review"):
        codex.request_review("antigravity", str(repo), base, h3, prev_head_commit_id=h2, thread=old)
    # `thread` continues a review: it needs the previous head.
    with pytest.raises(ValueError, match="needs prev_head_commit_id"):
        claude.request_review("codex", str(repo), base, h3, thread=old)
    # A cancelled review isn't continued either.
    Service(bus, HUMAN).cancel(new)
    with pytest.raises(ValueError, match="is not your review"):
        claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h, thread=new)
    # And without `thread`, the cancelled one no longer competes.
    res = claude.request_review("codex", str(repo), base, h3, prev_head_commit_id=h2)
    assert res["thread"]["id"] == old
