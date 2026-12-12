"""#356: a Codex reviewer's commands with network on reach a test's own server on their loopback
directly.  Codex sets NO_PROXY empty after applying shell_environment_policy, so the commands'
one startup file (BASH_ENV, and ZDOTDIR's .zshenv for zsh) is agent-bus's own, read-only, and
sets NO_PROXY to the loopback names only; with network off there is no proxy, and no startup file."""
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from agent_bus import peers
from agent_bus.peers import LOOPBACK_NO_PROXY, PEER_SHELL_STARTUP, PeerSetupError

from test_peer_commands import codex_argv, flag_values


def guard(env, network):
    configs = flag_values(codex_argv(env, {"copy": "/w/t-x/copy", "network": network, "tag": "j-1"}, args=[]), "-c")
    table = next(c for c in configs if c.startswith("shell_environment_policy.set="))
    return tomllib.loads("g = " + table.split("=", 1)[1])["g"]


def test_the_startup_file_sets_only_the_loopback_no_proxy():
    text = PEER_SHELL_STARTUP.read_text()
    code = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    # And, since #374, the copy's temporary directory (tests/test_papercuts_374.py), in one block.
    assert code[0] == f"export NO_PROXY={LOOPBACK_NO_PROXY} no_proxy={LOOPBACK_NO_PROXY}"
    assert code[1] == 'if [ -n "${AGENT_BUS_TMPDIR-}" ]; then' and code[-1] == "fi" and len(code) == 7
    assert [ln.split("=")[0].split()[-1] for ln in code if "export " in ln] == ["NO_PROXY", "TMPDIR"]
    assert LOOPBACK_NO_PROXY.split(",") == ["localhost", "127.0.0.1", "::1"]  # no private ranges
    # It is what bash -c and zsh -c read, and it sets exactly that.
    for shell, env in (("bash", {"BASH_ENV": str(PEER_SHELL_STARTUP)}), ("zsh", {"ZDOTDIR": str(PEER_SHELL_STARTUP.parent)})):
        exe = subprocess.run(["sh", "-c", f"command -v {shell}"], capture_output=True, text=True).stdout.strip()
        if not exe:
            continue
        out = subprocess.run([exe, "-c", 'printf "%s|%s" "$NO_PROXY" "$no_proxy"'], capture_output=True, text=True,
                             env={"PATH": os.environ["PATH"], "NO_PROXY": "", **env}).stdout
        assert out == f"{LOOPBACK_NO_PROXY}|{LOOPBACK_NO_PROXY}", shell


def test_it_is_installed_as_package_data():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    data = tomllib.loads(text)["tool"]["setuptools"]["package-data"]["agent_bus"]
    assert str(PEER_SHELL_STARTUP.relative_to(Path(peers.__file__).resolve().parent)) in data


def test_network_on_points_bash_and_zsh_at_it(env):
    g = guard(env, True)
    assert g["BASH_ENV"] == str(PEER_SHELL_STARTUP) and g["ZDOTDIR"] == str(PEER_SHELL_STARTUP.parent)
    assert "NO_PROXY" not in g and "no_proxy" not in g  # codex overwrites those: the file sets them
    assert g["ENV"] == ""


def test_network_off_has_no_startup_file(env):
    g = guard(env, False)
    assert g["BASH_ENV"] == "" and g["ZDOTDIR"] == "/w/t-x/copy.no-startup-files"


def test_a_missing_startup_file_refuses_the_turn(env, monkeypatch, tmp_path):
    monkeypatch.setattr(peers, "PEER_SHELL_STARTUP", tmp_path / "gone" / ".zshenv")
    with pytest.raises(PeerSetupError, match="startup file"):
        guard(env, True)
