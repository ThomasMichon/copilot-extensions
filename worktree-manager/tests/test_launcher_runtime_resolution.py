"""Exercise the launcher's runtime python resolution without a co-deployed resolver."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from agent_procutil import no_window_kwargs

_HARNESS = (
    "$ErrorActionPreference = 'Stop'\n"
    "$tokens = $null; $errors = $null\n"
    "$ast = [Management.Automation.Language.Parser]::ParseFile("
    "$env:FIXTURE_LAUNCHER, [ref]$tokens, [ref]$errors)\n"
    "if ($errors.Count) { throw 'launcher parse failed' }\n"
    "$script:AgentHome = $env:USERPROFILE\n"
    "foreach ($name in 'Read-FootprintSelectorStrict', 'Read-RuntimeSelector', "
    "'Test-SameRuntimePath', 'Get-ActiveMigrationFenceId', 'Resolve-FallbackRuntimeRoot', "
    "'Test-RuntimeSlotComplete', 'Resolve-SlotPython', 'Resolve-RuntimePython') {\n"
    "  $function = $ast.Find({ param($node) "
    "$node -is [Management.Automation.Language.FunctionDefinitionAst] "
    "-and $node.Name -eq $name }, $true)\n"
    "  . ([scriptblock]::Create($function.Extent.Text))\n"
    "}\n"
    "$RuntimeDir = $env:FIXTURE_ROOT\n"
    "$runtimeResolver = Join-Path $RuntimeDir 'bin\\resolve-runtime.ps1'\n"
    "[Console]::WriteLine('RESULT:' + [string](Resolve-RuntimePython))\n"
)


def _slot_python(root: Path, version: str, relative: str, *, complete: bool = True) -> Path:
    slot = root / "versions" / version
    python = slot / relative
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    if complete:
        (slot / ".install-complete.json").write_text(
            json.dumps({
                "version": version,
                "completed_at": "2026-12-22T00:00:00Z",
                "pid": 1,
            }),
            encoding="utf-8",
        )
    return python


def _resolve(tmp_path: Path, root: Path) -> str:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    harness = tmp_path / "resolve.ps1"
    harness.write_text(_HARNESS, encoding="utf-8")
    env = dict(
        os.environ,
        FIXTURE_LAUNCHER=str(Path(__file__).resolve().parents[1] / "bin" / "launch-session.ps1"),
        FIXTURE_ROOT=str(root),
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        cwd=tmp_path, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    return str(next(line[7:] for line in result.stdout.splitlines() if line.startswith("RESULT:")))


def test_application_slot_resolves_without_resolver(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    python = _slot_python(root, "1.2.3-dev1", ".venv/Scripts/python.exe")
    (root / "current-version").write_text("1.2.3-dev1\n", encoding="utf-8")
    assert _resolve(tmp_path, root) == str(python)


def test_last_known_good_used_when_current_slot_is_incomplete(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    python = _slot_python(root, "1.0.0", "Scripts/python.exe")
    (root / "current-version").write_text("9.9.9", encoding="utf-8")
    (root / "last-known-good").write_text("1.0.0", encoding="utf-8")
    assert _resolve(tmp_path, root) == str(python)


def test_invalid_marker_and_fenced_resolver_do_not_resolve(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    _slot_python(root, "1.2.3", ".venv/Scripts/python.exe")
    (root / "current-version").write_text("..\\evil", encoding="utf-8")
    assert _resolve(tmp_path, root) == ""

    (root / "current-version").write_text("1.2.3", encoding="utf-8")
    (root / "bin").mkdir()
    (root / "bin" / "resolve-runtime.ps1").write_text(
        "$AwPy = $null\n$AwFenced = 'migration'\n", encoding="utf-8",
    )
    assert _resolve(tmp_path, root) == ""


def test_incomplete_slot_without_marker_does_not_resolve(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    _slot_python(root, "1.2.3-dev1", ".venv/Scripts/python.exe", complete=False)
    (root / "current-version").write_text("1.2.3-dev1\n", encoding="utf-8")
    assert _resolve(tmp_path, root) == ""
