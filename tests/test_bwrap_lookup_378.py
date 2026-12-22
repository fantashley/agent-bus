"""#378 (t-971591, P4): the bwrap a command turn's sandbox is launched with is agent-bus's pick
(``launcher``: the configured ``bwrap_path``, else a fixed system place, else for Codex its own
bundled one), never one found on the PATH the worker inherited.  So the same machine and config
launch a command turn the same way, with the same gate fingerprint, whether the worker was started
by a Claude Code session's MCP server (whose PATH holds a bwrap), the user's shell (whose PATH may
hold none) or an SSH command."""
import os
import time
from pathlib import Path

import pytest

from agent_bus import broker, doctor, isolation, launcher, livecheck, peers, snapshot
from agent_bus import config as cfg
from agent_bus.launcher import codex_takes  # the real one: the suite's fixture stands in for it
from agent_bus.peers import CodexAdapter, adapter

from conftest import pass_isolation
from test_agy_commands_17 import grant, spec_env
from test_claude_commands_17 import offline
from test_isolation_gate_32 import sign_in
from test_peer_commands import conf_data, opt_in, run_review, write_conf
from test_review_path_on_path_319 import elf, executable, policy_path, same


def bwrap_path(env, path):
    data = conf_data(env)
    data["bwrap_path"] = path
    write_conf(env, data)


def none_fixed(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "FIXED", (str(tmp_path / "sw" / "bwrap"), str(tmp_path / "usr" / "bwrap")))


# ------------------------------------------------------------------ the lookup


def test_the_config_then_the_fixed_places_in_order_and_never_the_path(env, monkeypatch, tmp_path):
    a, b = elf(tmp_path / "a" / "bwrap"), elf(tmp_path / "b" / "bwrap")
    on_path = elf(tmp_path / "on-path" / "bwrap")
    monkeypatch.setenv("PATH", f"{Path(on_path).parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(launcher, "FIXED", (str(tmp_path / "none" / "bwrap"), a, b))
    assert launcher.find(cfg.Config.load()) == launcher.Found(a, "system")
    assert launcher.find(None) == launcher.Found(a, "system") and broker.bwrap_path() == a
    os.remove(a)
    assert launcher.find(cfg.Config.load()).path == b
    os.remove(b)
    found = launcher.find(cfg.Config.load())
    assert found.path is None and "no usable bwrap" in found.why and on_path not in found.why
    assert str(tmp_path / "none" / "bwrap") in found.why and a in found.why
    # The config's is the only one looked at, by its real location.
    link = tmp_path / "link"
    os.symlink(on_path, link)
    bwrap_path(env, str(link))
    assert launcher.find(cfg.Config.load()) == launcher.Found(on_path, "config")


def test_a_configured_bwrap_that_wont_do_is_an_error_not_a_reason_to_look_further(env, monkeypatch, tmp_path):
    good = elf(tmp_path / "good" / "bwrap")
    monkeypatch.setattr(launcher, "FIXED", (good,))
    bwrap_path(env, str(tmp_path / "gone" / "bwrap"))
    found = launcher.find(cfg.Config.load())
    assert found.path is None and found.why == f"bwrap_path ({tmp_path / 'gone' / 'bwrap'}) is missing"
    d = tmp_path / "dir"
    d.mkdir()
    bwrap_path(env, str(d))
    assert "is not a file" in launcher.find(cfg.Config.load()).why
    plain = tmp_path / "plain"
    plain.write_text("x")
    bwrap_path(env, str(plain))
    assert "is not executable" in launcher.find(cfg.Config.load()).why
    # And through to the turn: no commands, the reason and what to do.
    conf = cfg.Config.load()
    why = adapter("codex", conf).commands_unavailable()
    assert why.startswith(f"bwrap_path ({plain}) is not executable: set `bwrap_path`")
    assert "doctor --live --agent codex" in why
    offline(env)
    bwrap_path(env, str(plain))
    monkeypatch.setattr(broker.platform, "system", lambda: "Linux")  # the suite also runs on macOS
    assert "bwrap_path" in adapter("claude", cfg.Config.load()).commands_unavailable()


def test_bwrap_path_must_be_absolute(env):
    for bad in ("bwrap", "bin/bwrap", 7, ""):
        bwrap_path(env, bad)
        with pytest.raises(ValueError, match="bwrap_path must be the absolute path"):
            cfg.Config.load()


def test_off_linux_no_bwrap_is_looked_for(env, monkeypatch):
    monkeypatch.undo()  # the real ``supported``
    monkeypatch.setattr(launcher.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("XDG_STATE_HOME", str(env["tmp"] / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(env["tmp"] / "config"))
    assert not launcher.supported()
    found = launcher.find(cfg.Config.load())
    assert found.path is None and "only on Linux (this is Darwin)" in found.why
    ad = adapter("codex", cfg.Config.load())
    # Codex's own sandbox there: command turns as before, the directories in the prompt's prefix.
    assert ad.commands_unavailable() is None and ad.commands_path(["/d"]) is None
    assert isolation._launcher(env["bus"], ad, None) == {"bwrap": isolation.NATIVE}


def test_codex_takes_a_bwrap_whose_help_names_what_codex_needs(tmp_path):
    ok = executable(tmp_path / "ok", "#!/bin/sh\necho '  --as-pid-1  x'; echo '  --perms OCTAL' >&2\n")
    old = executable(tmp_path / "old", "#!/bin/sh\necho '  --as-pid-1  x'\n")
    assert codex_takes(ok) is None
    assert codex_takes(old) == "lacks --perms, so Codex would use another one"
    assert "can't be read" in codex_takes(str(tmp_path / "gone"))
    assert "could not be run" in codex_takes(elf(tmp_path / "elf"))


# ------------------------------------------------------------------ Codex: the pinned copy


def codex_package(env, tmp_path):
    """A Codex package as its installers lay it out: bin/codex, codex-resources/bwrap."""
    pkg = tmp_path / "pkg"
    (pkg / "bin").mkdir(parents=True)
    os.symlink(env["tmp"] / "bin" / "fake-codex", pkg / "bin" / "codex")
    own = elf(pkg / "codex-resources" / "bwrap")
    Path(own).write_bytes(Path(own).read_bytes() + b"codex's own")
    return pkg, own


def test_codex_gets_the_systems_bwrap_else_its_own_else_no_commands(env, monkeypatch, tmp_path, system_bwrap):
    conf = cfg.Config.load()
    ad = adapter("codex", conf)
    guard, found = ad.pinned_bwrap()
    assert found == launcher.Found(system_bwrap, "system") and same(os.path.join(guard, "bwrap"), system_bwrap)
    assert ad.commands_unavailable() is None and ad.commands_path([]).split(os.pathsep)[0] == guard
    # None in the fixed places, and codex's own isn't found from a bare executable.
    none_fixed(monkeypatch, tmp_path)
    assert launcher.bundled(None) == [] and ad.pinned_bwrap()[0] is None
    why = ad.commands_unavailable()
    assert why.startswith("no usable bwrap (bubblewrap): no bwrap at ") and "set `bwrap_path`" in why
    assert ad.commands_path(["/d"]) is None
    # Codex's own, beside its executable: pinned like any other.
    pkg, own = codex_package(env, tmp_path)
    assert launcher.bundled(str(pkg / "bin" / "codex"))[0] != own  # the link is followed: the fake's directory
    real_pkg = tmp_path / "real"
    (real_pkg / "bin").mkdir(parents=True)
    exe = executable(real_pkg / "bin" / "codex", (env["tmp"] / "bin" / "fake-codex").read_text())
    own = elf(real_pkg / "codex-resources" / "bwrap")
    data = conf_data(env)
    data.setdefault("peers", {}).setdefault("codex", {})["command"] = exe
    write_conf(env, data)
    ad = adapter("codex", cfg.Config.load())
    guard, found = ad.pinned_bwrap()
    assert found == launcher.Found(own, "bundled") and same(os.path.join(guard, "bwrap"), own)
    # Claude's broker never takes Codex's.
    assert launcher.find(cfg.Config.load()).path is None


def test_a_system_bwrap_codex_cant_be_pinned_to_is_passed_over(env, monkeypatch, tmp_path):
    script = executable(tmp_path / "sw" / "bwrap", "#!/usr/bin/env bash\nexec /usr/bin/bwrap \"$@\"\n")
    old, good = elf(tmp_path / "old" / "bwrap"), elf(tmp_path / "good" / "bwrap")
    Path(good).write_bytes(Path(good).read_bytes() + b"good")
    monkeypatch.setattr(launcher, "FIXED", (script, old, good))
    monkeypatch.setattr(launcher, "codex_takes", lambda path: "lacks --perms, so Codex would use another one"
                        if same(path, old) else None)
    ad = adapter("codex", cfg.Config.load())
    guard, found = ad.pinned_bwrap()
    assert found.path == good and same(os.path.join(guard, "bwrap"), good)
    # The broker runs a bwrap by its path: it takes the first.
    assert launcher.find(cfg.Config.load()).path == script
    monkeypatch.setattr(launcher, "FIXED", (script, old))
    why = ad.commands_unavailable()
    assert f"{script} can't be pinned (not a plain ELF executable" in why and f"{old} lacks --perms" in why
    # A configured one that can't be pinned: an error, though a fixed place holds a good one.
    monkeypatch.setattr(launcher, "FIXED", (good,))
    bwrap_path(env, script)
    assert adapter("codex", cfg.Config.load()).commands_unavailable().startswith(
        f"bwrap_path ({script}) can't be pinned")


def test_codex_is_asked_about_the_guard_copy_it_would_run_not_the_source(env, monkeypatch, tmp_path):
    """codex-1 on #389: a bwrap that works where it is may not as a copy (a library it finds
    beside itself), and Codex would then run its own while the gate fingerprints the guard."""
    here, good = elf(tmp_path / "here" / "bwrap"), elf(tmp_path / "good" / "bwrap")
    Path(good).write_bytes(Path(good).read_bytes() + b"good")
    monkeypatch.setattr(launcher, "FIXED", (here, good))
    asked = []

    def takes(path):
        asked.append(path)
        return "could not be run to see what it supports" if same(path, here) and path != here else None
    monkeypatch.setattr(launcher, "codex_takes", takes)
    ad = adapter("codex", cfg.Config.load())
    guard, found = ad.pinned_bwrap()
    assert found.path == good and same(os.path.join(guard, "bwrap"), good)
    assert here not in asked and good not in asked  # only ever the copies
    assert all(a.startswith(str(snapshot.work_root()) + os.sep) for a in asked)
    assert ad.commands_path([]).split(os.pathsep)[0] == guard
    monkeypatch.setattr(launcher, "FIXED", (here,))
    why = ad.commands_unavailable()
    assert f"{here} could not be run" in why and "(as copied to " in why


def test_a_codex_review_without_a_bwrap_stays_read_only_and_says_why(env, no_spawn, monkeypatch, tmp_path):
    opt_in(env)
    none_fixed(monkeypatch, tmp_path)
    on_path = elf(tmp_path / "on-path" / "bwrap")
    monkeypatch.setenv("PATH", f"{Path(on_path).parent}{os.pathsep}{os.environ['PATH']}")
    tid, by = run_review(env, monkeypatch, reviewers=("codex",))
    call = by["codex"]
    assert not call["cwd"].startswith(str(snapshot.work_root() / tid) + os.sep) or not call["cwd_writable"]
    assert policy_path(call["argv"]) is None
    events = [e["text"] for e in env["bus"].events(tid) if e["kind"] == "commands"]
    assert len(events) == 1 and events[0].startswith("codex stays read-only in this job: no usable bwrap")
    assert "set `bwrap_path`" in events[0] and "doctor --live --agent codex" in events[0]


def test_every_codex_command_turn_starts_its_path_with_the_guard(env, no_spawn, monkeypatch, system_bwrap):
    opt_in(env)  # no review_path: before #378 the commands' PATH was then the worker's own
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    guard, *rest = policy_path(by["codex"]["argv"]).split(os.pathsep)
    assert os.listdir(guard) == ["bwrap"] and same(os.path.join(guard, "bwrap"), system_bwrap)
    assert rest == list(dict.fromkeys(e for e in os.environ["PATH"].split(os.pathsep) if os.path.isabs(e)))
    assert " PATH=" not in by["codex"]["prompt"]


# ------------------------------------------------------------------ the same evidence for every caller


def launches(env, participant, repo, dirs):
    """{mode: fingerprint} of ``participant``'s launches in ``repo`` as a worker describes them."""
    conf = cfg.Config.load()
    out = {}
    for prof in livecheck.profiles(env["bus"], conf, participant, [repo]):
        assert not prof["problems"], prof["problems"]
        out[prof["label"]] = prof["fingerprint"]
    return out


def test_two_callers_paths_give_the_same_launch_and_the_same_evidence(env, gated, monkeypatch, tmp_path):
    """The issue's case: a worker a Claude Code session started has a bwrap first on its PATH; one
    the user's shell started has none."""
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex", "claude"}))
    sign_in(env)
    repo = str(env["repo"])
    d = os.path.realpath(str(elf(tmp_path / "venv" / "bin" / "pytest")).rsplit("/", 1)[0])
    opt_in(env, review_path=[d])
    offline(env)
    base = os.environ["PATH"]
    claude_code = elf(tmp_path / "nix" / "store" / "x-bubblewrap-0.13.1" / "bin" / "bwrap")
    Path(claude_code).write_bytes(Path(claude_code).read_bytes() + b"claude code's")
    seen = {}
    for caller, path in (("claude code", f"{Path(claude_code).parent}{os.pathsep}{base}"), ("shell", base),
                         ("ssh", "/usr/bin:/bin" + os.pathsep + str(env["tmp"] / "bin"))):
        monkeypatch.setenv("PATH", path)
        ad = adapter("codex", cfg.Config.load(), repo=repo)
        assert ad.commands_unavailable() is None
        cpath = ad.commands_path([d])
        desc, problems = isolation.describe(env["bus"], ad, "commands", repo, repo, cpath, [d])
        assert not problems, problems
        seen.setdefault("codex", set()).add(isolation.fingerprint(desc))
        seen.setdefault("codex guard", set()).add(cpath.split(os.pathsep)[0])
        seen.setdefault("codex profiles", set()).add(
            tuple(sorted(p["label"] for p in livecheck.profiles(env["bus"], cfg.Config.load(), "codex", [repo]))))
    assert all(len(v) == 1 for v in seen.values()), seen
    assert any(label.startswith("commands") for label in next(iter(seen["codex profiles"])))
    # Evidence recorded as one caller lets the other's turn through.
    monkeypatch.setenv("PATH", f"{Path(claude_code).parent}{os.pathsep}{base}")
    pass_isolation(env, mode="commands", repo=repo, dirs=[d])
    monkeypatch.setenv("PATH", base)
    ad = adapter("codex", cfg.Config.load(), repo=repo)
    g = isolation.gate(env["bus"], cfg.Config.load(), ad, "commands", repo, repo, ad.commands_path([d]), [d])
    assert g["ok"], g["error"]


def test_a_changed_bwrap_is_named_with_where_it_came_from(env, gated, monkeypatch, tmp_path):
    sign_in(env)
    repo = str(env["repo"])
    pass_isolation(env, mode="commands", repo=repo)
    other = elf(tmp_path / "other" / "bwrap")
    Path(other).write_bytes(Path(other).read_bytes() + b"other")
    bwrap_path(env, other)
    conf = cfg.Config.load()
    ad = adapter("codex", conf, repo=repo)
    g = isolation.gate(env["bus"], conf, ad, "commands", repo, repo, ad.commands_path([]))
    assert not g["ok"] and "have no live isolation check for this launch configuration" in g["error"]
    changed = "; ".join(g["changed"])
    assert "the sandbox's bwrap (" in changed and f"the configured bwrap_path {other}" in changed
    assert "doctor --live --agent codex" in g["error"]


def test_read_only_evidence_keeps_its_check_revision(env, gated, monkeypatch, tmp_path):
    """Only the launches that run commands changed: a discussion's turn, a wrap-up's and a remote
    turn's (``remote._gate``: read-only) are fingerprinted as before, bwrap or none."""
    assert isolation.check_revision("codex", "read-only") == isolation.CHECK_RECIPES["codex"] == "5"
    assert isolation.check_revision("claude", "read-only") == isolation.CHECK_RECIPES["claude"] == "3"
    assert isolation.check_revision("codex", "commands") == isolation.check_revision("codex", "writable") == "5.1"
    assert isolation.check_revision("claude", "commands") == "3.2"  # #442
    sign_in(env)
    ad = adapter("codex", cfg.Config.load())
    desc, problems = isolation.describe(env["bus"], ad, "read-only", "/", "/")
    assert not problems and desc["check"] == "5" and desc["sandbox_launcher"] is None and "about" not in desc
    with_bwrap = isolation.fingerprint(desc)
    none_fixed(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", "/usr/bin:/bin" + os.pathsep + str(env["tmp"] / "bin"))  # an SSH command's
    desc, problems = isolation.describe(env["bus"], ad, "read-only", "/", "/")
    assert not problems and isolation.fingerprint(desc) == with_bwrap


# ------------------------------------------------------------------ the broker runs the gated file


def test_the_grant_names_the_gated_bwrap_and_the_broker_runs_no_other(env, monkeypatch, tmp_path, system_bwrap):
    monkeypatch.setattr(broker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(broker, "_probe", lambda bwrap: None)
    sha = broker.file_sha256(system_bwrap)
    g = {"descriptor": {"sandbox_launcher": {"bwrap": system_bwrap, "sha256": sha, "broker": "b"}}}
    assert isolation.granted_bwrap(g) == {"bwrap": system_bwrap, "bwrap_sha256": sha}
    # A launch that isn't gated (Antigravity's): the one the config picks now.
    assert isolation.granted_bwrap({}, cfg.Config.load()) == {"bwrap": system_bwrap, "bwrap_sha256": sha}
    # Never Codex's copy as the broker's.
    assert isolation.granted_bwrap({"descriptor": {"sandbox_launcher": {"bwrap": "/g/bwrap", "sha256": "x"}}},
                                   cfg.Config.load())["bwrap"] == system_bwrap
    copy, path = grant(**isolation.granted_bwrap(g))
    spec = broker.load_spec(spec_env(path))
    assert (spec.bwrap, spec.bwrap_sha256) == (system_bwrap, sha)
    # Another bwrap where the lookup finds it: the grant's is still the one.
    other = elf(tmp_path / "other" / "bwrap")
    monkeypatch.setattr(launcher, "FIXED", (other,))
    assert broker.granted_bwrap(spec) == system_bwrap
    assert broker.bwrap_argv(spec, "", "/home/u", [], 7)[0] == system_bwrap
    # Its bytes changed since the gate: no command runs.
    Path(system_bwrap).write_bytes(Path(system_bwrap).read_bytes() + b"swapped")
    with pytest.raises(broker.SpecError, match="changed or went away since this turn started"):
        broker.run(spec, "true")
    os.remove(system_bwrap)
    with pytest.raises(broker.SpecError, match="changed or went away"):
        broker.granted_bwrap(spec)
    # A grant from a build before #378 names none: the lookup's.
    copy, path = grant()
    old = broker.load_spec(spec_env(path))
    assert old.bwrap is None and broker.granted_bwrap(old) == other
    none_fixed(monkeypatch, tmp_path)
    with pytest.raises(broker.SpecError, match="no usable bwrap"):
        broker.granted_bwrap(old)


def test_a_new_grant_always_names_its_bwrap_or_isnt_written(env, monkeypatch, tmp_path, system_bwrap):
    """codex-3 on #389: an ungated launch whose bwrap can't be pinned gets no grant, so a grant
    without one is only ever an older build's."""
    conf = cfg.Config.load()
    with monkeypatch.context() as m:
        m.setattr(broker, "file_sha256", lambda path: None)  # execute-only, or gone since
        with pytest.raises(OSError, match="can't be read to pin it"):
            isolation.granted_bwrap({}, conf)
    with pytest.raises(OSError, match="no digest"):
        grant(bwrap=system_bwrap)
    none_fixed(monkeypatch, tmp_path)
    with pytest.raises(OSError, match="no usable bwrap"):
        isolation.granted_bwrap({}, conf)


def test_a_malformed_bwrap_in_a_grant_is_refused(env):
    import json
    copy, path = grant(bwrap="/b/bwrap", bwrap_sha256="x")
    data = json.loads(Path(path).read_text())
    for bad in ({"bwrap": "bwrap"}, {"bwrap": 7}, {"bwrap_sha256": None}):
        Path(path).write_text(json.dumps({**data, **bad}))
        with pytest.raises(broker.SpecError, match="malformed"):
            broker.load_spec(spec_env(path))


def test_a_claude_command_turn_is_granted_the_bwrap_it_was_gated_with(env, no_spawn, monkeypatch, system_bwrap):
    opt_in(env)
    offline(env)
    monkeypatch.setattr(broker, "unavailable", lambda *a, **k: None)
    seen = []
    real = broker.write_spec

    def write_spec(*a, **k):
        seen.append(k)
        return real(*a, **k)
    monkeypatch.setattr(broker, "write_spec", write_spec)
    run_review(env, monkeypatch, reviewers=("claude",))
    assert seen and all(k["bwrap"] == system_bwrap and k["bwrap_sha256"] == broker.file_sha256(system_bwrap)
                        for k in seen)


# ------------------------------------------------------------------ doctor says so


def test_doctor_says_where_command_turns_cant_run_and_what_to_do(env, gated, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(isolation, "GATED", frozenset({"codex", "claude"}))
    sign_in(env)
    repo = str(env["repo"])
    opt_in(env)
    conf = cfg.Config.load()
    assert livecheck.commands_off(conf, "codex", [repo]) == []
    assert livecheck.commands_off(conf, "claude", [repo]) == []  # not opted in: nothing asked for
    none_fixed(monkeypatch, tmp_path)
    off = livecheck.commands_off(conf, "codex", [repo, repo])
    assert len(off) == 1 and off[0][0] == f"{repo}, {repo}" and "no usable bwrap" in off[0][1]
    gate = doctor.gate_report(env["bus"], conf, "codex", repo)
    assert [g["mode"] for g in gate] == ["read-only", "commands"] and "no usable bwrap" in gate[1]["off"]
    monkeypatch.setattr(livecheck, "check_profile", lambda *a, **k: [["OK", "turn:fresh", ""]])
    doctor.live(env["bus"], conf, "codex", repos=[repo], real=False)
    out = capsys.readouterr().out
    assert f"NOTE         no commands turns in {repo} (its turns stay read-only): no usable bwrap" in out
    assert "set `bwrap_path` in agent-bus's config" in out and "commands, web search" not in out
    offline(env)
    monkeypatch.setattr(broker.platform, "system", lambda: "Linux")
    off = livecheck.commands_off(cfg.Config.load(), "claude", [repo])
    assert len(off) == 1 and "no usable bwrap" in off[0][1] and "not on agent-bus's PATH" not in off[0][1]


def test_a_head_build_from_before_this_isnt_used_where_commands_may_run():
    """Its command turns would be launched, and fingerprinted, by the worker's PATH: the job
    runs on the installed build instead (``Worker`` asks for the feature with ``peer_commands``)."""
    from agent_bus import headbuild, worker
    import inspect
    assert "bwrap_lookup" in headbuild.FEATURES
    assert '("bwrap_lookup",) if self.config.uses_peer_commands()' in inspect.getsource(worker)
