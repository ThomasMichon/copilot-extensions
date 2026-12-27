"""Regression tests for Windows Copilot executable resolution in default-setup.ps1."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
_DEFAULT_SETUP = _SCRIPTS_DIR / "default-setup.ps1"


def _run_resolver(tmp_path: Path, candidates: list[dict[str, str]]) -> str:
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")
    driver = tmp_path / "resolve_copilot.ps1"
    driver.write_text(
        "param([string]$Source,[string]$CandidateJson)\n"
        "$tokens=$null; $errors=$null\n"
        "$tree=[Management.Automation.Language.Parser]::ParseFile($Source,[ref]$tokens,[ref]$errors)\n"
        "if ($errors -and $errors.Count -gt 0) { throw ($errors | Out-String) }\n"
        "$resolver=$tree.Find({param($node) $node -is "
        "[Management.Automation.Language.FunctionDefinitionAst] -and "
        "$node.Name -eq 'Resolve-CopilotApplication'},$true)\n"
        ". ([scriptblock]::Create($resolver.Extent.Text))\n"
        "$script:candidates=@(ConvertFrom-Json -InputObject $CandidateJson)\n"
        "function Get-Command {\n"
        "  param([string]$Name,[string[]]$CommandType,[switch]$All,$ErrorAction)\n"
        "  $script:candidates | Where-Object {\n"
        "    $ext=[IO.Path]::GetExtension([string]$_.Source)\n"
        "    $kind=if ($ext -eq '.ps1') { 'ExternalScript' } else { 'Application' }\n"
        "    (-not $CommandType) -or ($kind -in $CommandType)\n"
        "  }\n"
        "}\n"
        "$resolved = Resolve-CopilotApplication\n"
        "if ($null -ne $resolved) { $resolved.Source }\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            shell, "-NoProfile", "-File", str(driver),
            str(_DEFAULT_SETUP), json.dumps(candidates),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _make_candidate(tmp_path: Path, kind: str) -> Path:
    directory = tmp_path / kind
    directory.mkdir(parents=True, exist_ok=True)
    if kind == "npm_cmd":
        target = directory / "copilot.cmd"
        target.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
        return target
    if kind == "npm_ps1":
        target = directory / "copilot.ps1"
        target.write_text("exit 0\n", encoding="utf-8")
        return target
    if kind == "npm_unix_shim":
        target = directory / "copilot"
        target.write_text("#!/bin/sh\nexec node \"$0.js\" \"$@\"\n", encoding="utf-8")
        return target
    if kind == "standalone_exe":
        target = directory / "copilot.exe"
        target.write_bytes(b"MZ")
        return target
    if kind == "forwarder_exe":
        target = directory / "copilot.exe"
        target.write_bytes(b"MZ")
        (directory / "copilot").write_text(
            "#!/bin/sh\n# vscode-copilot-launcher: forwards to another PATH command\n",
            encoding="utf-8",
        )
        return target
    if kind == "WindowsApps_exe":
        wa = tmp_path / "WindowsApps"
        wa.mkdir(parents=True, exist_ok=True)
        target = wa / "copilot.exe"
        target.write_bytes(b"MZ")
        return target
    if kind == "WindowsApps_unix":
        wa = tmp_path / "WindowsApps"
        wa.mkdir(parents=True, exist_ok=True)
        target = wa / "copilot"
        target.write_text("#!/bin/sh\n", encoding="utf-8")
        return target
    if kind == "upper_cmd":
        target = directory / "COPILOT.CMD"
        target.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
        return target
    if kind == "dir_exe":
        target = directory / "copilot.exe"
        target.mkdir()
        return target
    if kind == "missing_WindowsApps_exe":
        wa = tmp_path / "WindowsApps"
        wa.mkdir(parents=True, exist_ok=True)
        return wa / "copilot.exe"
    raise ValueError(f"unknown candidate kind: {kind}")


@pytest.mark.skipif(os.name != "nt", reason="Windows executable resolution regression")
@pytest.mark.parametrize(
    "kinds,expected_kind",
    [
        # Classic npm layout: copilot.cmd followed by extensionless Unix shim -> pick .cmd
        (["npm_cmd", "npm_unix_shim"], "npm_cmd"),
        # Extensionless Unix shim first -> must not be recorded as fallback
        (["npm_unix_shim", "npm_cmd"], "npm_cmd"),
        # Later native standalone .exe wins over both .cmd and extensionless Unix shim
        (["npm_cmd", "npm_unix_shim", "standalone_exe"], "standalone_exe"),
        # VS Code forwarder fallback preserved while extensionless Unix shim is ignored
        (["forwarder_exe", "npm_cmd", "npm_unix_shim"], "forwarder_exe"),
        # PowerShell wrapper fallback works when only .ps1 + extensionless shim exist
        (["npm_ps1", "npm_unix_shim"], "npm_ps1"),
        # Standalone native .exe still wins over .ps1 wrapper
        (["npm_ps1", "npm_unix_shim", "standalone_exe"], "standalone_exe"),
        # Uppercase Windows wrapper extension is still accepted while Unix shim is skipped
        (["upper_cmd", "npm_unix_shim"], "upper_cmd"),
        # A directory named copilot.exe is skipped in favor of a valid wrapper
        (["dir_exe", "npm_cmd"], "npm_cmd"),
        # Only extensionless Unix shim -> returns nothing instead of triggering WinError 193
        (["npm_unix_shim"], None),
        # WindowsApps .exe remains last-resort fallback when no other valid Windows candidate exists
        (["WindowsApps_exe"], "WindowsApps_exe"),
        # WindowsApps extensionless file or non-existent target is rejected
        (["WindowsApps_unix"], None),
        (["missing_WindowsApps_exe"], None),
    ],
)
def test_resolve_copilot_application_rejects_windows_unix_shims(
    tmp_path: Path, kinds: list[str], expected_kind: str | None,
) -> None:
    created = {kind: _make_candidate(tmp_path, kind) for kind in kinds}
    candidates = [{"Source": str(created[kind])} for kind in kinds]
    resolved = _run_resolver(tmp_path, candidates)
    if expected_kind is None:
        assert resolved == ""
    else:
        assert resolved == str(created[expected_kind])


@pytest.mark.skipif(os.name != "nt", reason="Windows end-to-end default-setup.ps1 regression")
def test_default_setup_launches_npm_cmd_when_sibling_unix_shim_is_on_path(
    tmp_path: Path,
) -> None:
    """End-to-end check: with an npm-style directory containing both `copilot`
    (POSIX #!/bin/sh) and `copilot.cmd` on PATH, default-setup.ps1 launches
    `copilot.cmd` and exits 0 instead of selecting the extensionless Unix shim."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")

    npm_dir = tmp_path / "npm-global"
    npm_dir.mkdir()
    marker = tmp_path / "launched-marker.txt"
    (npm_dir / "copilot").write_text(
        "#!/bin/sh\necho unix-shim-should-not-run\nexit 99\n",
        encoding="utf-8",
    )
    (npm_dir / "copilot.cmd").write_text(
        "@echo off\r\n"
        "> \"%COPILOT_LAUNCH_MARKER%\" echo launched-cmd\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )

    home = tmp_path / "home"
    home.mkdir()
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    env = os.environ.copy()
    env.pop("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", None)
    env["PATH"] = os.pathsep.join((str(npm_dir), system32))
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["COPILOT_LAUNCH_MARKER"] = str(marker)

    proc = subprocess.run(
        [
            shell, "-NoProfile", "-NoLogo", "-File",
            str(_DEFAULT_SETUP), "-Machine", "test",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8").strip() == "launched-cmd"


@pytest.mark.skipif(os.name != "nt", reason="Windows real-PATH .ps1 fallback regression")
def test_default_setup_launches_npm_ps1_when_only_ps1_and_unix_shim_are_on_path(
    tmp_path: Path,
) -> None:
    """Real-PATH check (no Get-Command stub): when PATH contains only `copilot.ps1`
    and an extensionless `copilot` POSIX shim, default-setup.ps1 discovers
    `copilot.ps1` via ExternalScript and launches it cleanly."""
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("pwsh is unavailable")

    npm_dir = tmp_path / "npm-ps1-only"
    npm_dir.mkdir()
    marker = tmp_path / "launched-ps1-marker.txt"
    (npm_dir / "copilot").write_text(
        "#!/bin/sh\necho unix-shim-should-not-run\nexit 99\n",
        encoding="utf-8",
    )
    (npm_dir / "copilot.ps1").write_text(
        "Set-Content -LiteralPath $env:COPILOT_LAUNCH_MARKER -Value 'launched-ps1' -Encoding UTF8\n"
        "exit 0\n",
        encoding="utf-8",
    )

    home = tmp_path / "home"
    home.mkdir()
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    env = os.environ.copy()
    env.pop("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", None)
    env["PATH"] = os.pathsep.join((str(npm_dir), system32))
    env["HOSTNAME"] = "test-host"
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["COPILOT_LAUNCH_MARKER"] = str(marker)

    proc = subprocess.run(
        [
            shell, "-NoProfile", "-NoLogo", "-File",
            str(_DEFAULT_SETUP), "-Machine", "test",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8-sig").strip() == "launched-ps1"
