"""#352: a new session, thread or job id that hits one in use is drawn again, and a test can't
run in-process a job it also handed to a detached worker."""
import sqlite3
import subprocess

import pytest

from agent_bus import db, worker


def draws(monkeypatch, *values):
    """secrets.token_hex as db uses it, giving ``values`` in turn."""
    seq = iter(values)
    monkeypatch.setattr(db.secrets, "token_hex", lambda n: next(seq))


def test_a_thread_id_in_use_is_drawn_again(env, monkeypatch):
    bus = env["bus"]
    draws(monkeypatch, "aaaaaa", "aaaaaa", "aaaaaa", "bbbbbb")
    first = bus.create_thread("discussion", "g1", ["claude", "codex"], "claude")
    second = bus.create_thread("discussion", "g2", ["claude", "codex"], "claude")
    assert (first["id"], second["id"]) == ("t-aaaaaa", "t-bbbbbb")
    assert bus.thread("t-aaaaaa")["goal"] == "g1" and bus.thread("t-bbbbbb")["goal"] == "g2"


def test_job_and_session_ids_in_use_are_drawn_again_inside_their_transaction(env, monkeypatch):
    bus = env["bus"]
    t1 = bus.create_thread("discussion", "g1", ["claude", "codex"], "claude")
    t2 = bus.create_thread("discussion", "g2", ["claude", "codex"], "claude")
    draws(monkeypatch, "11111111", "11111111", "22222222", "33333333", "33333333", "44444444")
    j1, _ = bus.create_job(t1["id"], "discussion", {}, "k1")
    j2, _ = bus.create_job(t2["id"], "discussion", {}, "k2")
    assert (j1["id"], j2["id"]) == ("j-11111111", "j-22222222")
    assert (bus.register_session("codex"), bus.register_session("claude")) == ("s-33333333", "s-44444444")
    assert bus.job("j-22222222")["thread_id"] == t2["id"]  # the redraw committed with its transaction


def test_the_draws_are_bounded(env, monkeypatch):
    bus = env["bus"]
    draws(monkeypatch, *["cccccc"] * (db.ID_DRAWS + 1), "dddddd")
    bus.create_thread("discussion", "g", ["claude", "codex"], "claude")
    with pytest.raises(sqlite3.IntegrityError, match="threads.id"):
        bus.create_thread("discussion", "g", ["claude", "codex"], "claude")


def test_another_constraint_is_not_taken_for_an_id_in_use(env):
    bus = env["bus"]
    with pytest.raises(sqlite3.IntegrityError):
        bus._insert_new_id("t-", 3, "threads", "INSERT INTO threads (id, kind) VALUES (?, NULL)", ())


def test_a_job_handed_to_a_detached_worker_cant_also_run_in_process(env, monkeypatch):
    """conftest's one_worker_per_job: the race behind test_a_verified_claude_turn_runs's Nix
    failure fails at once instead (no worker is really started here)."""
    class Proc:
        pid = 1

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(worker.procinfo, "reap_later", lambda proc: None)
    bus = env["bus"]
    t = bus.create_thread("discussion", "g", ["claude", "codex"], "claude")
    job, _ = bus.create_job(t["id"], "discussion", {}, "k")
    assert worker.launch(bus, job["id"])
    with pytest.raises(pytest.fail.Exception, match="no_spawn"):
        worker.Worker(bus, job["id"]).run()
    assert bus.job(job["id"])["status"] == "queued"  # never claimed
