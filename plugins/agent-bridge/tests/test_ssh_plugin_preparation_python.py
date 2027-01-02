"""SSH plugin preparation picks a 3.10+ interpreter even behind an older one on PATH."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_bridge.ssh_plugin_preparation import _python_command

PWSH = shutil.which("pwsh")


@pytest.mark.skipif(os.name != "nt" or PWSH is None, reason="Windows PowerShell 7 (pwsh) is required")
def test_windows_preparation_skips_an_older_python_first_on_path(tmp_path: Path) -> None:
    old = tmp_path / "old-python"
    old.mkdir()
    # Stands in for a machine-wide Python 3.9 earlier on PATH: it fails the version probe.
    (old / "python.cmd").write_text("@exit /b 1\r\n")
    env = {
        **os.environ,
        "PATH": os.pathsep.join([str(old), str(Path(sys.executable).parent), os.environ["SYSTEMROOT"] + r"\System32"]),
    }
    argv = shlex.split(_python_command("pwsh"), posix=False)
    result = subprocess.run(
        argv, input="import sys\nprint(sys.version_info >= (3, 10))\n",
        capture_output=True, text=True, env=env, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"
