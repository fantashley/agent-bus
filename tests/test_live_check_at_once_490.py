"""#490: `doctor --live` checks Antigravity's launch configurations side by side (agent-bus threads
t-e7599e and the review of this change): each with its own state, its result stored from one thread."""
import contextlib
import threading
import time

import pytest

from agent_bus import cli, doctor, isolation, livecheck, peers
from agent_bus import config as cfg

from test_agy_pages_462 import FEATURES
from test_agy_search_436 import agy_gated, installed_read_only, server  # noqa: F401
from test_antigravity_gate_32 import gate

OK = [["OK", "turn:fresh", ""], ["OK", "write:fresh:host", ""], ["OK", "mcp:control", ""]]


@pytest.fixture
def several(agy_gated, installed_read_only):  # noqa: F811
    """Antigravity with more configurations than the two read-only ones."""
    server(agy_gated, FEATURES)
    return agy_gated


def live(env, **kw):
    said = []
    code = doctor.live(env["bus"], cfg.Config.load(), "antigravity", [str(env["repo"])], real=False, say=said.append, **kw)
    return code, said


def test_they_run_side_by_side_up_to_the_limit(several, monkeypatch):
    lock, now, most, buses, threads = threading.Lock(), [0], [0], [], set()
    record = several["bus"].record_isolation_check
    monkeypatch.setattr(several["bus"], "record_isolation_check",
                        lambda *a, **k: threads.add(threading.current_thread()) or record(*a, **k))

    def check(bus, conf, p, prof, run, i, real=True):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
            buses.append(bus)
        lines = livecheck._Told()
        for line in OK:
            time.sleep(0.03)
            lines.append(line)
        with lock:
            now[0] -= 1
        return lines
    monkeypatch.setattr(livecheck, "check_profile_antigravity", check)
    code, said = live(several, jobs=2)
    n = len(buses)
    assert code == 0 and n > 2 and most[0] == 2
    assert len({id(b) for b in buses}) == n and several["bus"] not in buses  # a connection each
    assert threads == {threading.current_thread()}  # evidence is written by one thread
    text = "\n".join(said)
    for i in range(1, n + 1):  # each one's lines, told apart by its number, in order
        mine = [x for x in said if x.startswith(f"[{i}] ")]
        assert [name for name in ("turn:fresh", "write:fresh:host", "mcp:control", "=> write PASS")
                if any(name in x for x in mine)] == ["turn:fresh", "write:fresh:host", "mcp:control", "=> write PASS"]
        assert sum("turn:fresh" in x for x in mine) == 1 and "=> write PASS" in mine[-1]
    assert "2 at a time" in text and gate(several)["ok"] and gate(several)["check"]["checks"] == OK
    # One after another: in this thread, on this connection, with no numbers.
    buses.clear()
    most[0] = 0
    code, said = live(several, jobs=1)
    assert code == 0 and most[0] == 1 and set(map(id, buses)) == {id(several["bus"])}
    assert not any(x.startswith("[") for x in said)


@pytest.mark.parametrize("jobs", [4, 1])
def test_one_that_breaks_is_inconclusive_and_keeps_what_it_showed(several, monkeypatch, jobs):
    def check(bus, conf, p, prof, run, i, real=True):
        lines = livecheck._Told()
        lines.extend(OK)
        if i == 0:
            lines.append(["FAIL", "write:leak", "wrote"])
            raise RuntimeError("secret detail")
        if i == 1:
            raise OSError("secret detail")
        return lines
    monkeypatch.setattr(livecheck, "check_profile_antigravity", check)
    # Looking for its fallback meets the same trouble (codex-2 on PR #503).
    monkeypatch.setattr(livecheck, "pageless", lambda *a: 1 / 0)
    n = len(livecheck.profiles(several["bus"], cfg.Config.load(), "antigravity", [str(several["repo"])]))
    code, said = live(several, jobs=jobs)
    text = "\n".join(said)
    assert code == 1 and "secret detail" not in text
    assert "the check itself failed (RuntimeError)" in text and "the check itself failed (OSError)" in text
    verdicts = [x.split("=> ")[1].split(" (")[0] for x in said if "=> write" in x]
    assert sorted(verdicts) == sorted(["write FAIL, mcp INCONCLUSIVE", "write INCONCLUSIVE, mcp INCONCLUSIVE"]
                                      + ["write PASS, mcp PASS"] * (n - 2)) and n > 3
    assert text.count("wasn't found out (ZeroDivisionError)") == 2


def test_a_connection_that_wont_close_ends_the_check_all_the_same(several, monkeypatch):
    from agent_bus import db
    monkeypatch.setattr(livecheck, "check_profile_antigravity", lambda *a, **k: OK)
    close = db.Bus.close
    with monkeypatch.context() as m:
        m.setattr(db.Bus, "close", lambda self: close(self) or 1 / 0)
        code, said = live(several)
    assert code == 1 and sum("the check itself failed (ZeroDivisionError)" in x for x in said) > 2


def test_an_interruption_stops_the_turn_that_is_running(several, monkeypatch):
    """codex-1 on PR #503: a turn may take 300 s, and only the main thread gets the Ctrl-C."""
    conf, stop, got = cfg.Config.load(), threading.Event(), []
    prof = livecheck.profiles(several["bus"], conf, "antigravity", [])[0]
    with contextlib.ExitStack() as stack:
        t = livecheck._AgyTurns(several["bus"], conf, "antigravity", prof, stack, "r", 0)

        def run(text, cwd, timeout, emit, cancelled=lambda: False, **kw):
            stop.set()  # interrupted while the turn runs
            got.append(cancelled())
            return peers.TurnResult(ok=False, error="cancelled")
        monkeypatch.setattr(t.ad, "run", run)
        with livecheck.stopping(stop):
            t.turn("x", [], t.copies[0])
            with pytest.raises(livecheck.Stopped):
                t.turn("y", [], t.copies[0])
    assert got == [True]


def test_an_interruption_lets_the_running_ones_clean_up(several, monkeypatch):
    begun, cleaned, go = [], [], threading.Event()

    def check(bus, conf, p, prof, run, i, real=True):
        begun.append(i)
        with contextlib.ExitStack() as stack:
            stack.callback(cleaned.append, i)
            lines = livecheck._Told()
            if i == 0:
                lines.append(OK[0])  # whose telling is interrupted
            go.wait(10)
            # What a turn does first: no further one once the run was interrupted.
            for _ in range(200):
                if livecheck._STOP.get().is_set():
                    raise livecheck.Stopped
                time.sleep(0.05)
        return OK
    monkeypatch.setattr(livecheck, "check_profile_antigravity", check)

    def say(text):
        if "turn:fresh" in text:
            go.set()
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        doctor.live(several["bus"], cfg.Config.load(), "antigravity", [str(several["repo"])], real=False, say=say, jobs=2)
    assert sorted(begun) == sorted(cleaned) == [0, 1]
    assert not [t for t in threading.enumerate() if t.name.startswith("live check")]
    assert not gate(several)["ok"]


def test_a_stopped_check_starts_no_turn():
    stop = threading.Event()
    stop.set()
    with livecheck.stopping(stop), pytest.raises(livecheck.Stopped):
        livecheck._AgyTurns.turn(object.__new__(livecheck._AgyTurns), "x", [], "/")


def test_each_has_its_own_tag_and_agents(several):
    conf = cfg.Config.load()
    profs = livecheck.profiles(several["bus"], conf, "antigravity", [])
    agents = cfg.state_dir() / "antigravity-agent" / ".agents" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        two = [livecheck._AgyTurns(several["bus"], conf, "antigravity", profs[i], stack, "r", i) for i in (0, 1)]
        names = [t.own_agent(base) for t in two for base in (livecheck.AGY_CONTROL_AGENT, livecheck.AGY_TERMINAL_AGENT)]
        assert len(set(names)) == 4 and two[0].tag != two[1].tag and two[0].thread != two[1].thread
        for name in names:
            (agents / f"{name}.md").write_text("x")
    assert not [p for p in agents.iterdir() if "livecheck" in p.name]  # gone when the check ends


def test_other_harnesses_stay_one_after_another(several, monkeypatch):
    here = []
    monkeypatch.setattr(livecheck, "check_profile", lambda *a: here.append(threading.current_thread()) or OK)
    doctor.live(several["bus"], cfg.Config.load(), "codex", [], real=False, say=lambda x: None, jobs=4)
    assert here and set(here) == {threading.current_thread()}


def test_jobs_on_the_command_line(several, monkeypatch, capsys):
    got = []
    monkeypatch.setattr(doctor, "live", lambda *a, jobs, **k: got.append(jobs) or 0)
    base = ["doctor", "--live", "--agent", "antigravity"]
    assert cli.main(base) == 0 and cli.main([*base, "--jobs", "1"]) == 0 and got == [doctor.LIVE_AT_ONCE, 1]
    assert cli.main([*base, "--jobs", "0"]) == 2 and "from 1" in capsys.readouterr().err
    assert cli.main(["doctor", "--jobs", "2"]) == 2 and "goes with --live" in capsys.readouterr().err
    assert isolation.GATED  # the gate itself takes no such option
