"""#490: `doctor --live` shows each line as it is known, says how long each configuration took, checks
one alone (--profile), and a refusal names the repo to check (agent-bus thread t-e7599e)."""
import re
import shlex

import pytest

from agent_bus import cli, doctor, isolation, livecheck
from agent_bus import config as cfg

from test_isolation_gate_32 import gate, sign_in
from test_read_repos import set_repos

OK = [["OK", "turn:fresh", ""], ["OK", "write:fresh:host", "denied"], ["OK", "mcp:control", ""]]


def run(env, *args, **kw):
    said = []
    code = doctor.live(env["bus"], cfg.Config.load(), "codex", real=False, say=said.append, *args, **kw)
    return code, said


def test_each_line_is_said_when_it_is_known(env, gated, monkeypatch):
    sign_in(env)
    at, said = [], []

    def check(*a):
        lines = livecheck._Told()
        lines.append(OK[0])
        at.append(said[-1])
        lines += OK[1:2]
        at.append(said[-1])
        return lines + OK[2:]  # one it returns without adding it is said at the end
    monkeypatch.setattr(livecheck, "check_profile", check)
    assert doctor.live(env["bus"], cfg.Config.load(), "codex", real=False, say=said.append) == 0
    assert "turn:fresh" in at[0] and "write:fresh:host (denied)" in at[1]
    text = "\n".join(said)
    n = text.count("=> write PASS, mcp PASS")
    assert n >= 2 and all(text.count(name) == n for name in ("turn:fresh", "write:fresh:host", "mcp:control"))
    assert len(re.findall(r"=> write PASS, mcp PASS .*, \d+ s", text)) == n
    assert gate(env)["ok"] and gate(env)["check"]["checks"] == OK  # all of them are the evidence


def test_lines_are_told_only_while_someone_listens():
    told = []
    with livecheck.telling(told.append):
        lines = livecheck._Told()
        lines.extend(OK)
    lines.append(["OK", "later", ""])
    assert told == OK and len(lines) == 4


def test_one_configuration_alone(env, gated, monkeypatch, capsys):
    sign_in(env)
    checked = []
    monkeypatch.setattr(livecheck, "check_profile", lambda bus, conf, p, prof, run, i: checked.append(prof["label"]) or OK)
    monkeypatch.setattr(livecheck, "real_pair", lambda *a, **k: pytest.fail("no paid pair"), raising=False)
    profs = livecheck.profiles(env["bus"], cfg.Config.load(), "codex", [])
    assert len(profs) > 1
    fp = profs[1]["fingerprint"]
    assert cli.main(["doctor", "--live", "--agent", "codex", "--profile", fp[:12].upper()]) == 0
    out = capsys.readouterr().out
    assert checked == [profs[1]["label"]] and f"{profs[1]['label']} · {fp[:12]}" in out and "1 launch configuration(s)" in out
    for bad in ("", "zz"):
        with pytest.raises(ValueError) as e:
            run(env, only=bad)
        assert fp[:12] in str(e.value) and "names none" in str(e.value)
    assert len(checked) == 1
    assert cli.main(["doctor", "--profile", fp]) == 2 and "goes with --live" in capsys.readouterr().err


def test_a_refusal_names_the_repo_to_check(env, gated, monkeypatch):
    sign_in(env)
    repo = env["tmp"] / "my repo"
    repo.mkdir()
    set_repos(env, [str(repo)])
    hint = f"`agent-bus doctor --live --agent codex --repo {shlex.quote(str(repo))}`"
    assert hint in gate(env, repo=str(repo))["error"]
    assert "`agent-bus doctor --live --agent codex`" in gate(env)["error"]  # from no repo
    assert isolation.hint_for(cfg.Config.load(), "codex", str(env["tmp"])).endswith("--agent codex")  # not allowed
    # What it names is enough for that turn.
    monkeypatch.setattr(livecheck, "check_profile", lambda *a: OK)
    assert cli.main([*shlex.split(hint.strip("`"))[1:], "--no-real"]) == 0
    assert gate(env, repo=str(repo))["ok"]
