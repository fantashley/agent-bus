"""#151 stage 3: `agent-bus pr watch`, opt-in push watching.  It polls GitHub read-only, reviews a
new head once it has been unchanged for the cooldown, drafts once every verdict is in, stops when
the PR is merged or closed, and never posts.  GitHub is the fake `gh` (tests/fake_gh.py)."""

import fcntl
import json
import time

import pytest

from agent_bus import cli, prwatch
from test_pr_cli import URL, gh, posts, run, sh, start  # noqa: F401  (gh is a fixture)
from test_review_rounds import run_job

T0 = 1_000_000.0
SPAWN_LOOP = prwatch.spawn_loop  # the real one (conftest's env fixture stubs it)


@pytest.fixture
def loops(monkeypatch):
    started = []
    monkeypatch.setattr(prwatch, "spawn_loop", lambda bus: started.append(1))
    return started


def watch_row(bus):
    return dict(bus._one("SELECT * FROM pr_watches"))


def state(bus):
    return json.loads(bus._one("SELECT state FROM pr_reviews")["state"])


def watch(capsys, *extra):
    rc, out, err = run(capsys, "pr", "watch", URL, *extra)
    assert rc == 0, err
    return out


def due(bus, at):
    """Make the watch due at ``at`` (a test's clock, not the wall clock)."""
    bus.conn.execute("UPDATE pr_watches SET next_poll=?", (at,))


def gh_reads(gh):
    return [c for c in gh["read"]().get("calls", []) if c["method"] == "GET"]


def test_watch_needs_a_review_and_sane_bounds(env, gh, capsys, loops):
    rc, _, err = run(capsys, "pr", "watch", URL)
    assert rc == 2 and "isn't under review" in err
    tid = start(env, gh, capsys)
    for flag, value in (("--interval", "5"), ("--cooldown", "0"), ("--interval", "999999")):
        rc, _, err = run(capsys, "pr", "watch", URL, flag, value)
        assert rc == 2 and "between" in err, (flag, value)
    out = watch(capsys)
    assert "Nothing is posted" in out and loops
    w = watch_row(env["bus"])
    assert (w["enabled"], w["interval_s"], w["cooldown_s"], w["status"]) == (1, 300, 600, "watching")
    out = watch(capsys, "--interval", "120")  # keeps the cooldown it had
    w = watch_row(env["bus"])
    assert (w["interval_s"], w["cooldown_s"]) == (120, 600)
    assert "stopped watching" in watch(capsys, "--off")
    assert watch_row(env["bus"])["enabled"] == 0
    assert "isn't being watched" in watch(capsys, "--off")
    acts = [a["detail"] for a in env["bus"].human_actions(tid) if a["command"] == "pr watch"]
    assert [a["watch"] for a in acts] == ["on", "on", "off"]


def test_an_agent_shell_can_watch_and_the_watcher_acts_as_pr_watch(env, gh, capsys, loops, monkeypatch):
    from agent_bus.db import PR_AGENT
    tid = start(env, gh, capsys)
    monkeypatch.setenv(cli.HARNESS_ENV[0], "1")  # as if an agent's shell tool ran it
    for argv in (["watch", URL], ["watch", URL, "--off"]):
        rc, _, err = run(capsys, "pr", *argv)
        assert rc == 0 and "HUMAN_ONLY" not in err, argv
    acts = [a["detail"] for a in env["bus"].human_actions(tid) if a["command"] == "pr watch"]
    assert [(a["watch"], a["actor"]) for a in acts] == [("on", PR_AGENT), ("off", PR_AGENT)]


def test_cooldown_coalesces_pushes_then_reviews_and_drafts_never_posts(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys, "--interval", "60", "--cooldown", "600")
    due(bus, T0)
    # The first pass is still running (queued): nothing to draft yet.
    assert prwatch.tick(bus, now=T0) == []
    assert watch_row(bus)["seen_head"] == gh["h1"] and watch_row(bus)["next_poll"] == T0 + 60
    assert prwatch.tick(bus, now=T0 + 30) == []  # not due: no poll at all
    run_job(bus, tid)  # both reviewers ask for changes
    [line] = prwatch.tick(bus, now=T0 + 60)
    w = watch_row(bus)
    assert "ready" in line and w["drafted"].startswith("0-") and w["digest"]
    d = prwatch.pb.Store.of(bus, URL).drafts / w["drafted"]
    assert (d / "draft.md").exists()
    assert prwatch.tick(bus, now=T0 + 120) == []  # drafted once

    # The author pushes twice; only the head that stays put is reviewed.
    h2 = gh["push"]("hello world\nline two\n", "fix")
    [line] = prwatch.tick(bus, now=T0 + 180)
    assert "new head" in line and bus.thread(tid)["refs"]["head_commit_id"] == gh["h1"]
    h3 = gh["push"]("hello, world\nline two\n", "fix again")
    prwatch.tick(bus, now=T0 + 240)
    assert watch_row(bus)["seen_at"] == T0 + 240 and h3 != h2
    watch(capsys, "--interval", "60", "--cooldown", "600")  # (re)started: the cooldown under way is kept
    assert watch_row(bus)["seen_at"] == T0 + 240
    for t in (T0 + 300, T0 + 600, T0 + 780):  # inside the cooldown of h3
        due(bus, t)
        prwatch.tick(bus, now=t)
        assert bus.thread(tid)["refs"]["head_commit_id"] == gh["h1"]
    assert watch_row(bus)["next_poll"] == T0 + 840  # its cooldown's end, not a full interval on
    [line] = prwatch.tick(bus, now=T0 + 840)
    assert "follow-up" in line
    assert bus.thread(tid)["refs"]["head_commit_id"] == h3
    assert bus.thread(tid)["refs"]["requested_by"] == "pr:watch"  # never as the human (#151)
    assert state(bus)["last_reviewed_head"] == h3 and state(bus)["revision"] == 1
    acts = [a["detail"] for a in bus.human_actions(tid) if a["command"] == "pr watch-loop"]
    assert acts == [] or acts[-1]["watch"] == "update"  # recorded with the loop's provenance (CLI only)
    # Its pass runs: no draft until every verdict is in.
    prwatch.tick(bus, now=T0 + 900)
    assert watch_row(bus)["drafted"].startswith("0-")
    run_job(bus, tid)
    [line] = prwatch.tick(bus, now=T0 + 960)
    assert "draft 1-" in line and h3[:12] in line
    assert posts(gh) == []  # nothing ever written to GitHub
    rc, out, _ = run(capsys, "pr", "list")
    assert "watch: watching" in out and "latest draft" in out


def test_no_pushback_on_replies_alone(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    s = gh["read"]()
    s["comments"] = [{"id": 5000, "body": "Disagree", "user": {"login": "author"}, "in_reply_to_id": 1}]
    gh["write"](comments=s["comments"])
    for i in range(3):
        due(bus, T0 + 60 * i)
        prwatch.tick(bus, now=T0 + 60 * i)
    assert len(bus.jobs(tid)) == 1  # the first pass only
    assert not [m for m in bus.history(tid)["messages"] if m["sender"] == "github:pr"]


def test_waits_for_a_running_pass_and_an_unfinished_post(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    h2 = gh["push"]("hello world\nline two\n", "fix")
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    prwatch.tick(bus, now=T0 + 60)
    assert watch_row(bus)["status"] == "waiting: a review pass is running"
    run_job(bus, tid)
    s = state(bus)
    s["posting"] = {"key": "k", "digest": "0" * 16}
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    prwatch.tick(bus, now=T0 + 120)
    assert watch_row(bus)["status"].startswith("waiting: a post didn't finish")
    assert bus.thread(tid)["refs"]["head_commit_id"] == gh["h1"]
    s["posting"] = None
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    prwatch.tick(bus, now=T0 + 180)
    assert bus.thread(tid)["refs"]["head_commit_id"] == h2


@pytest.mark.parametrize("pr_state", ["MERGED", "CLOSED"])
def test_stops_when_the_pr_merges_or_closes(env, gh, capsys, loops, pr_state):
    bus = env["bus"]
    start(env, gh, capsys)
    watch(capsys)
    s = gh["read"]()
    s["pr"]["state"] = pr_state
    gh["write"](pr=s["pr"])
    lines = []
    began = time.time()
    # The loop itself: it polls once, stops the watch, and exits with nothing left to watch.
    assert prwatch.loop(bus, until=began + 30, log=lambda line, **kw: lines.append(line)) == 0
    assert time.time() - began < 10
    [line] = lines
    assert line.endswith(f"stopped watching: the pull request was {pr_state.lower()}")
    w = watch_row(bus)
    assert w["enabled"] == 0 and w["status"] == f"stopped: the pull request was {pr_state.lower()}"
    reads = len(gh_reads(gh))
    due(bus, T0 + 1000)
    assert prwatch.tick(bus, now=T0 + 1000) == [] and len(gh_reads(gh)) == reads  # no more polls


def test_finish_stops_the_watch(env, gh, capsys, loops):
    bus = env["bus"]
    run_job(bus, start(env, gh, capsys))
    watch(capsys)
    rc, _, err = run(capsys, "pr", "finish", URL, "--reason", "done")
    assert rc == 0, err
    w = watch_row(bus)
    assert w["enabled"] == 0 and "finished" in w["status"]
    rc, _, err = run(capsys, "pr", "watch", URL)
    assert rc == 2 and "finished" in err


def test_failing_polls_back_off(env, gh, capsys, loops):
    bus = env["bus"]
    start(env, gh, capsys)
    watch(capsys, "--interval", "60")
    gh["write"](host="elsewhere.example")  # every gh call now fails
    waits = []
    at = T0
    for _ in range(9):
        due(bus, at)
        [line] = prwatch.tick(bus, now=at)
        w = watch_row(bus)
        waits.append(w["next_poll"] - at)
        at = w["next_poll"]
    assert waits == [60, 120, 240, 480, 960, 1920, 3600, 3600, 3600]
    assert w["enabled"] == 1 and "wrong host" in w["error"]
    gh["write"](host="github.com")
    due(bus, at)
    prwatch.tick(bus, now=at)
    assert (watch_row(bus)["errors"], watch_row(bus)["error"]) == (0, None)


def test_one_loop_at_a_time(env, gh, capsys, loops):
    bus = env["bus"]
    start(env, gh, capsys)
    watch(capsys)
    with open(prwatch.lock_path(bus), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert prwatch.loop_running(bus)
        assert prwatch.loop(bus, until=time.time() + 30) == 0  # turned away at once
    assert not prwatch.loop_running(bus)
    rc, out, _ = run(capsys, "pr", "list")
    assert "no watcher was running: started one" in out


def test_only_the_humans_own_commands_restart_the_loop(env, gh, capsys, loops, monkeypatch):
    """After a reboot (no loop holds the lock), the human's next command in their terminal starts
    the loop again (#224); an agent's shell, a headless peer or a passive command never does."""
    start(env, gh, capsys)
    rc, _, _ = run(capsys, "threads")
    assert rc == 0 and loops == []  # nothing watched: nothing to start
    watch(capsys)
    loops.clear()
    monkeypatch.setenv(cli.HARNESS_ENV[0], "1")  # an agent's shell
    for argv in (["threads"], ["pr", "list"], ["agents"]):
        rc, out, _ = run(capsys, *argv)
        assert rc == 0 and loops == [], argv
    assert "no watcher running: `agent-bus pr watch" in run(capsys, "pr", "list")[1]
    monkeypatch.delenv(cli.HARNESS_ENV[0])
    monkeypatch.setattr(cli, "harness_ancestor", lambda: "claude (pid 9)")
    run(capsys, "threads")
    assert loops == []
    monkeypatch.setattr(cli, "harness_ancestor", lambda: None)
    run(capsys, "doctor")
    assert loops == []  # passive
    run(capsys, "threads")
    assert loops == [1]  # the human's own terminal
    with open(prwatch.lock_path(env["bus"]), "a") as f:  # a loop runs: none started
        fcntl.flock(f, fcntl.LOCK_EX)
        run(capsys, "threads")
    assert loops == [1]


# ------------------------------------------------------------------ races and edges (review of #223)


def test_update_is_bound_to_the_head_that_cooled(env, gh, capsys, loops, monkeypatch):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    h2 = gh["push"]("hello world\nline two\n", "fix")
    due(bus, T0)
    prwatch.tick(bus, now=T0)  # h2's cooldown starts
    real, calls = prwatch.pb.pr_info, []

    def racing(*a):
        calls.append(1)
        info = real(*a)
        if len(calls) == 1:
            gh["push"]("hello, world\nline two\n", "pushed during the poll")
        return info
    monkeypatch.setattr(prwatch.pb, "pr_info", racing)
    [line] = prwatch.tick(bus, now=T0 + 60)
    assert "moved to" in line and "cooldown" in line
    assert bus.thread(tid)["refs"]["head_commit_id"] == gh["h1"] and len(bus.jobs(tid)) == 1
    assert state(bus)["last_reviewed_head"] == gh["h1"] and h2 != gh["read"]()["pr"]["headRefOid"]
    # The interruption was seen: the PR's head waits out a cooldown of its own, even if it's h2 again.
    w = watch_row(bus)
    assert (w["seen_head"], w["seen_at"]) == (None, None)


def test_the_watchers_update_is_audited_before_it_acts(env, gh, capsys, loops, monkeypatch):
    """#260 (antigravity-4): the loop records its `pr watch-loop` update first, as `pr update`
    does, so a failure partway still leaves the attempt audited."""
    from agent_bus import provenance
    from agent_bus.db import PR_WATCH
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    h2 = gh["push"]("hello world\nline two\n", "fix")
    due(bus, T0)
    prwatch.tick(bus, now=T0)  # h2's cooldown starts
    bus.human_provenance = provenance.collect("pr watch-loop")

    def broken(*a, **kw):
        raise RuntimeError("failed partway")
    monkeypatch.setattr(prwatch.pb, "update_locked", broken)
    prwatch.tick(bus, now=T0 + 60)
    acts = [a["detail"] for a in bus.human_actions(tid) if a["command"] == "pr watch-loop"]
    assert acts == [{"pr": "github.com/octo/widgets#7", "watch": "update", "head": h2, "actor": PR_WATCH}]


def test_a_stopped_watch_isnt_written_over_and_doesnt_act(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys)
    store = prwatch.pb.Store.of(bus, URL)
    gen = watch_row(bus)["gen"]
    watch(capsys, "--cooldown", "900")  # changed while a poll was in flight: its results don't count
    prwatch.set_fields(bus, store, gen, status="stale", next_poll=1)
    assert watch_row(bus)["status"] == "watching" and watch_row(bus)["cooldown_s"] == 900
    assert prwatch.act(bus, store, gen, lambda st: pytest.fail("acted on older settings")) == ("stopped", None)
    gen = watch_row(bus)["gen"]
    prwatch.stop(bus, store, "turned off")
    prwatch.set_fields(bus, store, gen, status="watching", next_poll=1)  # a poll still in flight
    w = watch_row(bus)
    assert (w["enabled"], w["status"]) == (0, "stopped: turned off")
    # Checked again under the PR's lock before acting.
    assert prwatch.act(bus, store, gen, lambda st: pytest.fail("acted after the stop")) == ("stopped", None)


def test_never_writes_over_a_draft_and_skips_a_v1_posted_head(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    rc, out, err = run(capsys, "pr", "draft", URL, "--event", "REQUEST_CHANGES")
    assert rc == 0, err
    mine = prwatch.Path(out.splitlines()[0]).parent
    # The human edits draft.json and hasn't run `pr show` yet: the watcher neither rewrites it nor
    # shows a digest for it (its preview would be stale).
    dj = json.loads((mine / "draft.json").read_text())
    dj["review"]["body"] += " edited"
    (mine / "draft.json").write_text(json.dumps(dj))
    watch(capsys)
    due(bus, T0)
    assert prwatch.tick(bus, now=T0) == []
    w = watch_row(bus)
    assert (w["drafted"], w["digest"]) == (None, None) and w["status"].startswith("watching; a draft of this pass")
    assert json.loads((mine / "draft.json").read_text()) == dj  # kept as it was
    # An imported review whose head the v1 helper posted: nothing to draft.
    import shutil
    shutil.rmtree(mine)
    s = state(bus)
    s["posted_heads"] = [gh["h1"]]
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    due(bus, T0 + 60)
    assert prwatch.tick(bus, now=T0 + 60) == [] and not mine.exists()


def test_an_over_long_draft_is_reported_not_skipped(env, gh, capsys, loops, monkeypatch):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys)
    monkeypatch.setattr(prwatch.pb, "MAX_BODY", 10)
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    w = watch_row(bus)
    assert w["status"].startswith("watching; a draft of this pass is in") and w["drafted"] is None
    d = prwatch.Path(w["status"].split("is in ")[1].split(": ")[0])
    assert (d / "draft.json").exists() and not (d / "draft.md").exists()
    rc, out, _ = run(capsys, "pr", "list")
    assert "latest draft" not in out and "None" not in out
    # Shortened and shown by the human: never written over.
    monkeypatch.setattr(prwatch.pb, "MAX_BODY", 60000)
    rc, out, err = run(capsys, "pr", "show", str(d))
    assert rc == 0, err
    before = (d / "draft.json").read_text()
    due(bus, T0 + 60)
    prwatch.tick(bus, now=T0 + 60)
    assert (d / "draft.json").read_text() == before and watch_row(bus)["drafted"] is None


def test_a_draft_changed_after_the_watcher_wrote_it_isnt_shown(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys)
    due(bus, T0)
    [line] = prwatch.tick(bus, now=T0)
    assert "ready" in line
    rc, out, _ = run(capsys, "pr", "list")
    assert "latest draft" in out
    rc, out, err = run(capsys, "pr", "draft", URL, "--event", "REQUEST_CHANGES")  # the human redrafts it
    assert rc == 0, err
    rc, out, _ = run(capsys, "pr", "list")
    assert "latest draft" not in out  # the recorded digest is no longer that draft's


def test_waits_on_a_failed_pass(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    job = bus.jobs(tid)[-1]
    bus.conn.execute("UPDATE jobs SET status='failed' WHERE id=?", (job["id"],))
    watch(capsys)
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    assert watch_row(bus)["status"].startswith("waiting: the last pass") and watch_row(bus)["drafted"] is None
    # A failed debrief changes no verdict: it doesn't hold the watcher up.
    bus.conn.execute("UPDATE jobs SET status='done' WHERE id=?", (job["id"],))
    debrief, _ = bus.create_job(tid, "debrief", {"peers": ["codex"]}, None)
    bus.conn.execute("UPDATE jobs SET status='failed' WHERE id=?", (debrief["id"],))
    due(bus, T0 + 60)
    prwatch.tick(bus, now=T0 + 60)
    assert watch_row(bus)["drafted"] is not None


def test_a_retarget_stays_pending_until_its_update_goes_through(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    s = state(bus)
    s["update_pending"] = True  # a retarget's update recorded the branch, then failed
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    watch(capsys, "--interval", "60", "--cooldown", "60")
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    assert watch_row(bus)["drafted"] is None  # behind: no draft from the old merge base
    [line] = prwatch.tick(bus, now=T0 + 60)
    assert "nothing to review" in line and "update_pending" not in state(bus)
    due(bus, T0 + 120)
    [line] = prwatch.tick(bus, now=T0 + 120)
    assert "ready" in line


def test_the_loop_gets_absolute_paths(env, monkeypatch, tmp_path):
    seen = {}

    class Popen:
        def __init__(self, argv, **kw):
            seen.update(argv=argv, env=kw["env"], cwd=kw["cwd"])
            self.pid = 1

        def wait(self):
            return 0
    monkeypatch.setattr(prwatch.subprocess, "Popen", Popen)
    monkeypatch.setattr(prwatch, "spawn_loop", SPAWN_LOOP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_BUS_ALLOW_HUMAN", "1")
    monkeypatch.setenv("AGENT_BUS_CONFIG", "conf.json")
    from agent_bus.db import Bus
    bus = Bus("rel.db")
    try:
        prwatch.spawn_loop(bus)
    finally:
        bus.close()
    assert seen["argv"][-2:] == ["pr", "watch-loop"]
    assert seen["env"]["AGENT_BUS_DB"] == str(tmp_path / "rel.db")
    assert seen["env"]["AGENT_BUS_CONFIG"] == str(tmp_path / "conf.json")
    assert "AGENT_BUS_ALLOW_HUMAN" not in seen["env"]  # it never acts as the human (#224)


def test_gh_and_git_calls_time_out(env, monkeypatch, tmp_path):
    slow = tmp_path / "slow-gh"
    slow.write_text("#!/bin/sh\nsleep 5\n")
    slow.chmod(0o755)
    monkeypatch.setenv("AGENT_BUS_GH", str(slow))
    monkeypatch.setattr(prwatch.pb, "GH_TIMEOUT_S", 0.3)
    began = time.time()
    with pytest.raises(prwatch.pb.Fail, match="timed out"):
        prwatch.pb.gh("github.com", ["api", "user"])
    assert time.time() - began < 3


def test_a_slow_poll_never_shortens_the_cooldown_or_interval(env, gh, capsys, loops, monkeypatch):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    gh["push"]("hello world\nline two\n", "fix")
    clock = [T0]
    real = prwatch.pb.pr_info

    def slow(*a):
        clock[0] += 100  # GitHub takes 100 s to answer
        return real(*a)
    monkeypatch.setattr(prwatch.pb, "pr_info", slow)
    due(bus, T0)
    prwatch.tick(bus, clock=lambda: clock[0])
    w = watch_row(bus)
    # Seen when GitHub answered, and next due a minute after that: not already due.
    assert w["seen_at"] == T0 + 100 and w["next_poll"] == T0 + 160
    # A failing slow poll backs off from when it failed.
    gh["write"](host="elsewhere.example")
    due(bus, clock[0])
    prwatch.tick(bus, clock=lambda: clock[0])
    assert watch_row(bus)["next_poll"] == clock[0] + 60 and clock[0] == T0 + 200


def test_draft_rechecks_a_pending_update_under_the_lock(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys)
    store = prwatch.pb.Store.of(bus, URL)
    s = state(bus)
    s["update_pending"] = True  # a manual update recorded a retarget while this poll waited
    w = watch_row(bus)
    assert prwatch.draft(bus, store, w["gen"], s, w, gh["h1"], "main") == ("watching", None)
    assert not store.drafts.exists()


def test_the_loop_relaunches_only_watched_reviews(env, gh, capsys, loops, monkeypatch):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys)
    from agent_bus import worker
    seen = []
    monkeypatch.setattr(worker, "relaunch_stalled", lambda b, only=None: seen.append(only) or [])
    prwatch.loop(bus, until=time.time() + 1.5, log=lambda *a, **k: None)
    assert seen and seen[0] == frozenset({tid})


def test_relaunch_only_touches_the_given_threads(env, no_spawn):
    from agent_bus import worker
    bus = env["bus"]
    jobs = {}
    for tid in ("t-aaaaaa", "t-bbbbbb"):
        bus.conn.execute("INSERT INTO threads (id, kind, goal, participants, initiator, status, round, max_rounds,"
                         " refs, created_at, updated_at) VALUES (?, 'review', 'g', '[]', 'claude', 'open', 1, 3,"
                         " '{}', 0, 0)", (tid,))
        jobs[tid], _ = bus.create_job(tid, "review", {}, None)
    bus.conn.execute("UPDATE jobs SET created_at=0, launched_at=0")
    assert worker.relaunch_stalled(bus, only=frozenset({"t-aaaaaa"})) == [jobs["t-aaaaaa"]["id"]]
    bus.conn.execute("UPDATE jobs SET launches=99, launched_at=0")
    bus.reap_unstarted(only=frozenset({"t-aaaaaa"}))
    assert bus.job(jobs["t-bbbbbb"]["id"])["status"] == "queued"
    assert bus.job(jobs["t-aaaaaa"]["id"])["status"] == "failed"


def test_a_push_seen_only_by_the_fetch_also_restarts_the_cooldown(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    h2 = gh["push"]("hello world\nline two\n", "fix")
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    # The author pushes again; GitHub's API still says h2, but the fetch gets the new commit.
    work = gh["work"]
    (work / "a.txt").write_text("hello, world\nline two\n")
    sh(work, "git", "commit", "-qam", "again")
    sh(work, "git", "push", "-qf", "origin", "HEAD:refs/pull/7/head")
    [line] = prwatch.tick(bus, now=T0 + 60)
    assert "pushed meanwhile" in line and "cooldown" in line
    w = watch_row(bus)
    assert (w["seen_head"], w["seen_at"], w["errors"]) == (None, None, 0)
    assert bus.thread(tid)["refs"]["head_commit_id"] == gh["h1"] and h2


def test_an_interrupted_draft_write_leaves_nothing_behind(env, gh, capsys, loops, monkeypatch):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys)
    real = prwatch.pb.write_draft

    def broken(out, draft):
        out.mkdir(parents=True)
        (out / "draft.json").write_text("{trunc")
        raise OSError("disk full")
    monkeypatch.setattr(prwatch.pb, "write_draft", broken)
    due(bus, T0)
    [line] = prwatch.tick(bus, now=T0)
    assert "disk full" in line
    store = prwatch.pb.Store.of(bus, URL)
    assert not store.drafts.exists() or not list(store.drafts.iterdir())  # nothing `pr post` could find
    monkeypatch.setattr(prwatch.pb, "write_draft", real)
    due(bus, T0 + 60)
    [line] = prwatch.tick(bus, now=T0 + 60)
    assert "ready" in line and prwatch.shown_draft(store, watch_row(bus))


# ------------------------------------------------------------------ deferred edges (#224)


def needs_you(capsys, tid):
    rc, out, err = run(capsys, "threads", "--json")
    assert rc == 0, err
    return next((t["needs_you"] for t in json.loads(out) if t["id"] == tid), None)


def test_threads_and_stream_show_the_watchers_draft_until_it_is_posted(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys, "--interval", "60")
    run_job(bus, tid)  # both reviewers ask for changes
    assert needs_you(capsys, tid) is None  # no draft yet
    due(bus, T0)
    [line] = prwatch.tick(bus, now=T0)
    assert "ready" in line
    w = watch_row(bus)
    note = needs_you(capsys, tid)
    assert "push watcher drafted" in note and f"--approved {w['digest']}" in note and w["drafted"] in note
    # `stream`: a draft already waiting when it starts is history, unless --from-start.
    rc, out, _ = run(capsys, "stream", tid, "--interval", "0")
    assert rc == 0 and "PR_DRAFT" not in out
    rc, out, _ = run(capsys, "stream", tid, "--from-start", "--interval", "0")
    [pr_line] = [x for x in out.splitlines() if x.startswith("PR_DRAFT")]
    assert pr_line.startswith(f"PR_DRAFT {tid} {prwatch.pb.Store.of(bus, URL).url}: ") and w["digest"] in pr_line
    rc, out, _ = run(capsys, "stream", tid, "--from-start", "--interval", "0", "--kinds", "review_verdict")
    assert "PR_DRAFT" not in out
    # Posted: nothing waits for the human any more.
    rc, _, err = run(capsys, "pr", "post", URL, "--approved", w["digest"])
    assert rc == 0, err
    assert needs_you(capsys, tid) is None
    # An unfinished post needs them too.
    s = state(bus)
    s["posting"] = {"key": "k", "digest": "d", "login": "me"}
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    assert "didn't finish" in needs_you(capsys, tid)
    assert posts(gh)  # (the human's own post, above)


def test_a_stale_draft_isnt_shown_as_waiting(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys, "--interval", "60")
    run_job(bus, tid)
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    assert needs_you(capsys, tid)
    s = state(bus)
    s["update_pending"] = True  # a retarget recorded, its follow-up not requested yet
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    assert needs_you(capsys, tid) is None
    s["update_pending"] = False
    s["last_reviewed_head"] = "f" * 40  # the review moved on to another head
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    assert needs_you(capsys, tid) is None
    s["last_reviewed_head"] = gh["h1"]
    bus.conn.execute("UPDATE pr_reviews SET state=?", (json.dumps(s),))
    assert needs_you(capsys, tid)
    watch(capsys, "--off")
    assert needs_you(capsys, tid) is None  # not watched: `pr list` and `pr draft` are the human's


def test_a_resolved_review_with_a_waiting_draft_is_listed(env, gh, capsys, loops, monkeypatch):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys, "--interval", "60")
    monkeypatch.setenv("FAKE_APPROVE", "codex,antigravity")
    run_job(bus, tid)
    assert bus.thread(tid)["status"] == "resolved"
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    rc, out, _ = run(capsys, "threads")  # open threads only, yet this one is listed
    assert tid in out and "push watcher drafted" in out


def test_review_watch_turns_watching_on_with_the_review(env, gh, capsys, loops):
    bus = env["bus"]
    rc, out, err = run(capsys, "pr", "review", URL, "--checkout", str(gh["checkout"]), "--reviewers",
                       "codex,antigravity", "--watch")
    assert rc == 0, err
    tid = out.split()[1].rstrip(":")
    assert "watching" in out and "Nothing is posted" in out and loops
    w = watch_row(bus)
    assert (w["enabled"], w["interval_s"], w["cooldown_s"]) == (1, 300, 600)
    acts = [a["detail"] for a in bus.human_actions(tid) if a["command"] == "pr review"]
    assert [a["watch"] for a in acts if "watch" in a] == ["on"]
    # Only for the review it started: one that replaced it meanwhile isn't watched.
    with pytest.raises(prwatch.pb.Fail, match="not watching it"):
        prwatch.cmd_watch(bus, URL, thread="t-000000")


def test_review_watch_after_a_finished_review_watches_the_new_one(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "120")
    rc, _, err = run(capsys, "pr", "finish", URL, "--reason", "enough")
    assert rc == 0, err
    rc, out, err = run(capsys, "pr", "review", URL, "--checkout", str(gh["checkout"]), "--reviewers",
                       "codex,antigravity", "--watch")
    assert rc == 0, err
    w = watch_row(bus)
    assert (w["enabled"], w["interval_s"], w["seen_head"], w["status"]) == (1, 120, None, "watching")


def test_watch_says_so_while_the_pr_is_busy(env, gh, capsys, loops):
    import threading
    bus = env["bus"]
    start(env, gh, capsys)
    store = prwatch.pb.Store.of(bus, URL)
    path = prwatch.pb.Path(f"{bus.path}.pr-locks") / f"{store.key}.lock"
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # as the watcher's fetch would
        threading.Timer(0.5, lambda: fcntl.flock(f, fcntl.LOCK_UN)).start()
        rc, out, err = run(capsys, "pr", "watch", URL)
    assert rc == 0 and "waiting for another action on" in err and "watching" in out
    rc, out, err = run(capsys, "pr", "watch", URL, "--off")
    assert rc == 0 and "waiting" not in err  # not busy: nothing said


def test_the_watcher_reaps_only_the_thread_it_acts_on(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    run_job(bus, tid)
    watch(capsys, "--interval", "60", "--cooldown", "60")
    gh["push"]("hello world\nline two\n", "fix")
    due(bus, T0)
    prwatch.tick(bus, now=T0)  # the cooldown starts
    # Another thread's worker died (its lease ran out): not the watcher's to reap.
    bus.conn.execute("INSERT INTO threads (id, kind, goal, participants, initiator, status, round, max_rounds,"
                     " refs, created_at, updated_at) VALUES ('t-other0', 'review', 'g', '[]', 'claude', 'open', 1,"
                     " 3, '{}', 0, 0)")
    other, _ = bus.create_job("t-other0", "review", {}, None)
    bus.conn.execute("UPDATE jobs SET status='running', lease_owner='w', lease_expires=0 WHERE id=?", (other["id"],))
    due(bus, T0 + 60)
    [line] = prwatch.tick(bus, now=T0 + 60)
    assert "follow-up" in line  # its update went through (a request, which reaps too)
    assert bus.job(other["id"])["status"] == "running" and bus.reap_only is None
    assert other["id"] in bus.reap()  # left to the human's own commands


def test_a_cancelled_review_or_changed_draft_isnt_shown_as_waiting(env, gh, capsys, loops):
    bus = env["bus"]
    tid = start(env, gh, capsys)
    watch(capsys, "--interval", "60")
    run_job(bus, tid)
    due(bus, T0)
    prwatch.tick(bus, now=T0)
    assert needs_you(capsys, tid)
    d = prwatch.pb.Store.of(bus, URL).drafts / watch_row(bus)["drafted"]
    body = json.loads((d / "draft.json").read_text())
    (d / "draft.json").write_text(json.dumps({**body, "review": {**body["review"], "event": "APPROVE"}}))  # redrafted or edited since
    assert needs_you(capsys, tid) is None
    (d / "draft.json").write_text(json.dumps(body))
    assert needs_you(capsys, tid)
    rc, _, err = run(capsys, "cancel", tid)  # the thread, not the pull request's review
    assert rc == 0, err
    assert needs_you(capsys, tid) is None


def test_turning_one_watch_off_restarts_the_others_loop(env, gh, capsys, loops):
    bus = env["bus"]
    start(env, gh, capsys)
    watch(capsys)
    # Another pull request, watched too (as `pr watch` would leave it).
    bus.conn.execute("INSERT INTO pr_watches (host, repo, pr, enabled, interval_s, cooldown_s, next_poll, status,"
                     " errors, created_at, updated_at) VALUES ('github.com', 'octo/other', 1, 1, 300, 600, 0,"
                     " 'watching', 0, 0, 0)")
    loops.clear()
    assert "stopped watching" in watch(capsys, "--off")
    assert loops == [1]  # after a reboot, the other watch's loop


def test_review_watch_reports_a_watcher_that_wont_start(env, gh, capsys, monkeypatch):
    def broken(bus):
        raise OSError("no log directory")
    monkeypatch.setattr(prwatch, "spawn_loop", broken)
    rc, out, err = run(capsys, "pr", "review", URL, "--checkout", str(gh["checkout"]), "--reviewers",
                       "codex,antigravity", "--watch")
    assert rc == 2 and "started t-" in err and "watching" in err and "couldn't be started" in err
    assert watch_row(env["bus"])["enabled"] == 1  # on: the human's next command starts its loop
