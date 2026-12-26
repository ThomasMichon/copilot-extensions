"""Windows snapshot stamping must not traverse ordinary trees through the provider."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from test_install_snapshot import _isolated_install_env, _stage_payload


@pytest.mark.guard
@pytest.mark.skipif(os.name != "nt", reason="Windows snapshot copy path")
def test_stamp_copies_payload_and_libraries_without_provider_recursion(tmp_path: Path) -> None:
    shell = shutil.which("powershell.exe")
    assert shell
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    installation = home / ".agent-ssh"
    probe = Path("nested [data]") / "example.bin"
    library = Path("libs") / "agent-procutil"
    for root in (payload / "src", tmp_path / library):
        (root / probe).parent.mkdir()
        (root / probe).write_bytes(b"\0\xff")

    harness = tmp_path / "stamp.ps1"
    harness.write_text(
        r"""
function Copy-Item {
    param($LiteralPath, $Destination, [switch]$Recurse, [switch]$Force)
    if ($Recurse -and [IO.Directory]::Exists($LiteralPath)) {
        throw "Unexpected recursive provider copy: $LiteralPath"
    }
    Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters
}
& $args[0] stamp -InstallDir $args[1]
exit $LASTEXITCODE
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
         str(harness), str(payload / "scripts" / "install.ps1"), str(installation)],
        env=_isolated_install_env(home), capture_output=True, text=True, timeout=30,
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = Path((installation / "payload-dir").read_text(encoding="utf-8-sig").strip())
    for root in (snapshot / "src", snapshot / library):
        assert (root / probe).read_bytes() == b"\0\xff"
