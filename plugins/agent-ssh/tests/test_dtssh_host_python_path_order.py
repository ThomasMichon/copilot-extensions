"""The dtssh host Python pre-check probes every ``python`` on PATH.

The launcher's daemon-instance helper already tries each PATH candidate, so the
installer's up-front check must not reject a usable interpreter just because an
older one (for example a machine-wide 3.9) comes first.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "transports" / "dtssh" / "scripts" / "install-host.ps1"
)
PWSH = shutil.which("pwsh")

pytestmark = pytest.mark.skipif(
    PWSH is None or os.name != "nt", reason="Windows PowerShell 7 (pwsh) is required"
)


def _python_check(path_dirs: list[Path]) -> subprocess.CompletedProcess[str]:
    assert PWSH is not None
    text = SCRIPT.read_text(encoding="utf-8-sig")
    start = text.index("function Assert-HostLauncherPython {")
    end = text.index("\nfunction ", start + 1)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "Set-StrictMode -Version Latest\n"
        f"$env:PATH = '{';'.join(str(d) for d in path_dirs)}'\n"
        + text[start:end]
        + "\nAssert-HostLauncherPython\nWrite-Host 'python-ok'\n"
    )
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=120, check=False,
    )


def test_launch_accepts_a_real_python_behind_an_older_one(tmp_path: Path) -> None:
    old_dir = tmp_path / "old-python"
    old_dir.mkdir()
    # Stands in for an older interpreter earlier on PATH: it fails the version probe.
    (old_dir / "python.cmd").write_text("@exit /b 1\r\n")
    proc = _python_check([old_dir, Path(sys.executable).parent])
    assert proc.returncode == 0, proc.stderr
    assert "python-ok" in proc.stdout
