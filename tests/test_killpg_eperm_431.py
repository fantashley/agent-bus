"""#431: on macOS, killpg answers EPERM for a group whose only members left are zombies.  A
turn's stop must not fail on it: _killpg polls until the group is gone and still escalates."""
import errno
import signal
import subprocess

from agent_bus import peers


def _exited_proc():
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    return proc


def _fake_killpg(monkeypatch, answers):
    """Replace os.killpg in peers: each signal's calls take the next answer from ``answers[sig]``
    (an exception class to raise, or None), repeating the last one."""
    calls = []

    def killpg(pid, sig):
        calls.append(sig)
        seq = answers[sig]
        answer = seq[min(sum(1 for c in calls if c == sig) - 1, len(seq) - 1)]
        if answer is not None:
            raise answer(errno.EPERM if answer is PermissionError else errno.ESRCH, "fake")

    monkeypatch.setattr(peers.os, "killpg", killpg)
    return calls


def test_an_eperm_on_sigterm_polls_until_the_zombies_are_reaped(monkeypatch):
    calls = _fake_killpg(monkeypatch, {
        signal.SIGTERM: [PermissionError],
        0: [PermissionError, PermissionError, ProcessLookupError],
        signal.SIGKILL: [None],
    })
    peers._killpg(_exited_proc())  # doesn't raise
    assert calls == [signal.SIGTERM, 0, 0, 0]


def test_an_eperm_that_never_clears_still_ends_with_sigkill(monkeypatch):
    monkeypatch.setattr(peers, "KILL_GRACE_S", 0.2)
    calls = _fake_killpg(monkeypatch, {
        signal.SIGTERM: [PermissionError],
        0: [PermissionError],
        signal.SIGKILL: [PermissionError],
    })
    peers._killpg(_exited_proc())  # doesn't raise
    assert calls[0] == signal.SIGTERM and calls[-1] == signal.SIGKILL
    assert set(calls[1:-1]) == {0}


def test_a_group_already_gone_returns_at_once(monkeypatch):
    calls = _fake_killpg(monkeypatch, {signal.SIGTERM: [ProcessLookupError], 0: [None], signal.SIGKILL: [None]})
    peers._killpg(_exited_proc())
    assert calls == [signal.SIGTERM]
