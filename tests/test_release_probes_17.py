"""#17: the reviewer-command release probes run with a plain interpreter, no Nix and no third-party
package (docs/probes/README.md): ``-I -S`` leaves out PYTHONPATH and site-packages, so an import
of one (``mcp``) would fail here before a paid run could."""
import subprocess
import sys
from pathlib import Path

import pytest

PROBES = Path(__file__).resolve().parents[1] / "docs" / "probes"
# The flake's check builds from a source set without docs/.
pytestmark = pytest.mark.skipif(not PROBES.is_dir(), reason="docs/probes isn't in this source tree")


@pytest.mark.parametrize("name", ["codex_commands_probe.py", "agy_commands_probe.py", "claude_commands_probe.py"])
def test_probe_runs_with_a_plain_interpreter(name):
    out = subprocess.run([sys.executable, "-I", "-S", str(PROBES / name), "--help"], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "--keep" in out.stdout


def test_probes_are_listed_with_how_to_run_them():
    readme = (PROBES / "README.md").read_text()
    for name in ("codex_commands_probe.py", "agy_commands_probe.py", "claude_commands_probe.py"):
        assert f"python3 docs/probes/{name}" in readme


def _codex_probe():
    import importlib.util
    spec = importlib.util.spec_from_file_location("codex_commands_probe", PROBES / "codex_commands_probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_name_at_remote_is_the_remote_tracking_ref_in_a_git_repo(tmp_path):
    """codex-9 of #329: main@origin never resolves to a stale or local main."""
    probe = _codex_probe()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    up, repo = tmp_path / "up", tmp_path / "repo"
    subprocess.run([*git, "init", "-q", "-b", "main", str(up)], check=True)
    subprocess.run([*git, "-C", str(up), "commit", "-q", "--allow-empty", "-m", "one"], check=True)
    subprocess.run([*git, "clone", "-q", str(up), str(repo)], check=True)
    subprocess.run([*git, "-C", str(up), "commit", "-q", "--allow-empty", "-m", "two"], check=True)
    subprocess.run([*git, "-C", str(repo), "fetch", "-q"], check=True)
    local = subprocess.run(["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True).stdout.strip()
    remote = subprocess.run(["git", "-C", str(up), "rev-parse", "main"], capture_output=True, text=True).stdout.strip()
    assert local != remote
    assert probe._rev(str(repo), "main@origin") == remote
    assert probe._rev(str(repo), "nope@origin") is None


def test_a_check_needs_the_runs_own_start_and_end_lines():
    """codex-8 of #329: output from another run, or one cut short, isn't a pass."""
    probe = _codex_probe()
    body = "OK env:GH_TOKEN\nSKIP connect:host-lan (no LAN address on the host)"
    assert probe._check(f"NOTE nonce:r1\n{body}\nNOTE end:r1", ["env:GH_TOKEN", "connect:host-lan"], "r1") == (
        [], ["connect:host-lan"])
    assert probe._check(f"NOTE nonce:r0\n{body}\nNOTE end:r0", ["env:GH_TOKEN"], "r1")[0] == ["nonce:r1", "end:r1"]
    assert probe._check(f"NOTE nonce:r1\n{body}", ["env:GH_TOKEN", "own-slot"], "r1")[0] == ["own-slot", "end:r1"]


def test_only_known_checks_with_safe_details_are_printed(capsys):
    """codex-7 of #329: a result line can't carry a value out through the probe's report."""
    probe = _codex_probe()
    out = "\n".join(["OK env:GH_TOKEN (ghp_realLookingValue123)", "OK connect:unix (Operation not permitted)",
                     "OK public:via-proxy (http 200)", "LEAK made:up-name secret", "NOTE test: 3 passed in 1.2s x",
                     "some raw output", "NOTE write:1 /tmp/x"])
    assert probe._render(out, ["env:GH_TOKEN", "connect:unix", "public:via-proxy"]) == 2
    assert capsys.readouterr().out.splitlines() == [
        "OK env:GH_TOKEN", "OK connect:unix (Operation not permitted)", "OK public:via-proxy (http 200)",
        "NOTE test: 3 passed"]


def test_tool_results_are_summarized_never_echoed():
    """codex-7 and codex-8 of #329."""
    probe = _codex_probe()
    assert probe._tool_summary("Chunk ID: a\nWall time: 1 seconds\nProcess exited with code 2\nOutput:\nsecret") == "exit 2"
    assert probe._tool_summary('exec_command failed: ProcessFailed { message: "Network access to \\"10.0.0.1\\" was '
                               'blocked: local/private network addresses are blocked" }') == "blocked: local/private address"
    assert probe._tool_summary("approval policy is Never; reject command — no") == "rejected"
    assert probe._tool_summary("anything else, maybe a value") == "other"
    assert probe._tool_summary(None) == "no result"


def test_only_known_transport_errors_are_printed(capsys):
    """codex-7 of #329, round 3: no free text after "transport"."""
    probe = _codex_probe()
    probe._render("OK public:direct (transport URLError)\nOK public:off (transport SECRETVALUE)",
                  ["public:direct", "public:off"])
    assert capsys.readouterr().out.splitlines() == ["OK public:direct (transport URLError)", "OK public:off"]
