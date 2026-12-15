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


def test_two_reviews_pinned_to_one_request_settle_by_label(env, no_spawn, monkeypatch):
    """codex-1: `thread` can pin two reviews to the same request; its repeat picks by label, never the newest."""
    claude, bus, repo, base, commit, h, old, new = two_reviews(env, monkeypatch, finish_newer=False)
    h2 = commit("two\n")
    one = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, thread=old, change_id="first")
    two = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, thread=new, change_id="second")
    assert one["job"]["id"] != two["job"]["id"]
    again = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, change_id="first")
    assert again["thread"]["id"] == old and again["job"]["id"] == one["job"]["id"]
    again = claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, change_id="second")
    assert again["thread"]["id"] == new and again["job"]["id"] == two["job"]["id"]
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h)
    assert e.value.code == "REVIEW_AMBIGUOUS" and old in e.value.message and new in e.value.message
    assert len(bus.jobs(old)) == 2 and len(bus.jobs(new)) == 2


def test_a_finished_review_with_the_label_is_weighed_before_unrelated_ones(env, no_spawn, monkeypatch):
    """codex-2: approved `first`, finished `first`, live `third`: change_id=first doesn't land on the oldest."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    m1 = commit("zero\n")
    m2 = commit("half\n")
    h = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    approved = claude.request_review("codex", str(repo), base, h, change_id="first")["thread"]["id"]
    run_job(bus, approved)
    monkeypatch.delenv("FAKE_APPROVE")
    done = claude.request_review("codex", str(repo), m1, h, change_id="first")["thread"]["id"]
    run_job(bus, done)
    claude.finish_review(done, "stopped")
    live = claude.request_review("codex", str(repo), m2, h, change_id="third")["thread"]["id"]
    run_job(bus, live)
    assert len({approved, done, live}) == 3
    h2 = commit("two\n")
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h, change_id="first")
    assert e.value.code == "REVIEW_AMBIGUOUS" and approved in e.value.message and f"{done} (finished)" in e.value.message
    assert live not in e.value.message
    # The live one's label picks it: the finished one is labelled otherwise.
    res = claude.request_review("codex", str(repo), m2, h2, prev_head_commit_id=h, change_id="third")
    assert res["thread"]["id"] == live


def test_thread_on_a_same_head_request_is_a_follow_up_unless_it_is_the_retry(env, no_spawn, monkeypatch):
    """codex-3: an approved pushback's repeat with `thread` is idempotent, and a finished review
    named at its head is closed, not a failed retry."""
    bus, repo = env["bus"], env["repo"]
    base, commit = git_repo(repo)
    h = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, h)["thread"]["id"]
    run_job(bus, tid)  # changes requested
    claude.send("PUSHBACK: the finding is wrong, see the test", thread=tid)
    monkeypatch.setenv("FAKE_APPROVE", "codex")
    push = claude.request_review("codex", str(repo), base, h, prev_head_commit_id=h, thread=tid)
    assert push["job"]["status"] == "queued" and bus.jobs(tid)[-1]["params"]["mode"] == "pushback"
    run_job(bus, tid)
    assert bus.thread(tid)["status"] == "resolved"
    again = claude.request_review("codex", str(repo), base, h, prev_head_commit_id=h, thread=tid)
    assert again["thread"]["id"] == tid and again["job"]["id"] == push["job"]["id"]
    monkeypatch.delenv("FAKE_APPROVE")
    other = claude.request_review("codex", str(repo), base, commit("two\n"))["thread"]["id"]
    run_job(bus, other)
    claude.finish_review(other, "stopped")
    h2 = bus.thread(other)["refs"]["head_commit_id"]
    with pytest.raises(BusError) as e:
        claude.request_review("codex", str(repo), base, h2, prev_head_commit_id=h2, thread=other)
    assert e.value.code == "THREAD_CLOSED"


def test_a_pushback_after_a_retry_may_name_its_thread(env, no_spawn, monkeypatch):
    """codex-3: the retry was spent and asked for changes; the pushback with `thread` is a pushback."""
    bus, repo = env["bus"], env["repo"]
    monkeypatch.setenv("FAKE_REPLY_CODEX", "Ran out of time before a verdict.")
    monkeypatch.setenv("FAKE_REPAIR_CODEX", "Still no verdict.")
    base, commit = git_repo(repo)
    head = commit("one\n")
    claude = Service(bus, "claude", bus.register_session("claude"))
    tid = claude.request_review("codex", str(repo), base, head)["thread"]["id"]
    run_job(bus, tid)
    assert bus.thread(tid)["status"] == "needs_human"
    monkeypatch.delenv("FAKE_REPLY_CODEX")
    monkeypatch.delenv("FAKE_REPAIR_CODEX")
    claude.request_review("codex", str(repo), base, head, prev_head_commit_id=head, thread=tid)  # the retry
    assert bus.jobs(tid)[-1]["params"]["mode"] == "retry"
    run_job(bus, tid)
    assert bus.review_standings(tid)["changes_requested"] == ["codex"]
    claude.send("It is not a typo: see the spec.", thread=tid)
    res = claude.request_review("codex", str(repo), base, head, prev_head_commit_id=head, thread=tid)
    assert res["job"]["status"] == "queued" and bus.jobs(tid)[-1]["params"]["mode"] == "pushback"
