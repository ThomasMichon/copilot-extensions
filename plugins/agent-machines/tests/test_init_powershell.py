from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

_INIT_PS1 = Path(__file__).parents[1] / "scripts" / "init.ps1"


def test_init_completion_color_is_attached_to_write_host() -> None:
    script = _INIT_PS1.read_text(encoding="utf-8")

    assert "} -ForegroundColor DarkGray" not in script
    assert (
        "Write-Host '  Try: agent-machines version' -ForegroundColor DarkGray"
        in script
    )


def _extract_versioned_activate_block() -> str:
    text = _INIT_PS1.read_text(encoding="utf-8")
    start = text.index("# === install-contract:v3 versioned-venv activate")
    end = text.index("# === end install-contract:v3 versioned-venv activate ===", start)
    return text[start:end]


@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize("prev_version", ["", "0.7.5"])
def test_versioned_activate_and_gc_tolerate_native_stderr_under_stop(
    tmp_path: Path, host: str, prev_version: str,
) -> None:
    """Under Windows PowerShell 5.1 with $ErrorActionPreference = 'Stop', stderr from
    versioned_runtime.py (such as `gc: legacy-bytecode ...`) must not raise a
    terminating NativeCommandError when the child exits 0."""
    exe = shutil.which(host)
    if exe is None:
        pytest.skip(f"{host} is not available on PATH")

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    log_path = tmp_path / "calls.txt"

    vr_stub = scripts_dir / "versioned_runtime.py"
    vr_stub.write_text(
        "import sys\n"
        f"with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "if 'current' in sys.argv:\n"
        f"    if {prev_version!r}:\n"
        f"        print({prev_version!r})\n"
        "    else:\n"
        "        print('no current version', file=sys.stderr)\n"
        "elif 'activate' in sys.argv:\n"
        "    print('activate: info on stderr', file=sys.stderr)\n"
        "elif 'gc' in sys.argv:\n"
        "    print('gc: legacy-bytecode {\"status\":\"ok\"}', file=sys.stderr)\n"
        "    print('gc: removed 0 old slot(s)')\n",
        encoding="utf-8",
    )

    fake_pkg = tmp_path / "fake_site"
    (fake_pkg / "agent_machines").mkdir(parents=True)
    (fake_pkg / "agent_machines" / "__init__.py").write_text(
        "import sys; print('import notice', file=sys.stderr)\n", encoding="utf-8",
    )

    block = _extract_versioned_activate_block()
    harness = tmp_path / "run_activate.ps1"
    harness.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        f"$env:PYTHONPATH = '{str(fake_pkg).replace(chr(39), chr(39)*2)}'\n"
        f"$VenvPython = '{str(sys.executable).replace(chr(39), chr(39)*2)}'\n"
        f"$InstallDir = '{str(install_dir).replace(chr(39), chr(39)*2)}'\n"
        "$SrcVersion = '0.7.6'\n"
        "$VersionedRuntime = $true\n"
        "$CellMode = $false\n"
        "function Write-Fail { param($m) Write-Error $m }\n"
        "function Write-Ok { param($m) Write-Output \"OK: $m\" }\n"
        "function Invoke-VersionedMarkComplete { return $true }\n"
        "function Assert-SourceRuntimeIdentity {}\n"
        + block.replace("$PSScriptRoot", f"'{str(scripts_dir).replace(chr(39), chr(39)*2)}'")
        + "\nWrite-Output \"EAP_AFTER=$ErrorActionPreference\"\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "OK: Runtime version 0.7.6 active" in result.stdout
    assert "EAP_AFTER=Stop" in result.stdout
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert any("activate 0.7.6 --no-link" in c for c in calls)
    if prev_version:
        assert any(f"gc --protect-pids --keep {prev_version}" in c for c in calls)
    else:
        assert any("gc --protect-pids" in c and "--keep" not in c for c in calls)


@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_versioned_activate_still_fails_on_nonzero_exit(tmp_path: Path, host: str) -> None:
    exe = shutil.which(host)
    if exe is None:
        pytest.skip(f"{host} is not available on PATH")

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    (scripts_dir / "versioned_runtime.py").write_text(
        "import sys\n"
        "if 'activate' in sys.argv:\n"
        "    print('activation error', file=sys.stderr)\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_pkg = tmp_path / "fake_site"
    (fake_pkg / "agent_machines").mkdir(parents=True)
    (fake_pkg / "agent_machines" / "__init__.py").write_text("", encoding="utf-8")

    block = _extract_versioned_activate_block()
    harness = tmp_path / "run_activate_fail.ps1"
    harness.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        f"$env:PYTHONPATH = '{str(fake_pkg).replace(chr(39), chr(39)*2)}'\n"
        f"$VenvPython = '{str(sys.executable).replace(chr(39), chr(39)*2)}'\n"
        f"$InstallDir = '{str(install_dir).replace(chr(39), chr(39)*2)}'\n"
        "$SrcVersion = '0.7.6'\n"
        "$VersionedRuntime = $true\n"
        "$CellMode = $false\n"
        "function Write-Fail { param($m) Write-Output \"FAIL: $m\" }\n"
        "function Write-Ok { param($m) Write-Output \"OK: $m\" }\n"
        "function Invoke-VersionedMarkComplete { return $true }\n"
        "function Assert-SourceRuntimeIdentity {}\n"
        + block.replace("$PSScriptRoot", f"'{str(scripts_dir).replace(chr(39), chr(39)*2)}'")
        + "\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "FAIL: Failed to activate versioned venv" in result.stdout
