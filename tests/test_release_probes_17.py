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


@pytest.mark.parametrize("name", ["codex_commands_probe.py", "agy_commands_probe.py"])
def test_probe_runs_with_a_plain_interpreter(name):
    out = subprocess.run([sys.executable, "-I", "-S", str(PROBES / name), "--help"], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "--keep" in out.stdout


def test_probes_are_listed_with_how_to_run_them():
    readme = (PROBES / "README.md").read_text()
    for name in ("codex_commands_probe.py", "agy_commands_probe.py"):
        assert f"python3 docs/probes/{name}" in readme
