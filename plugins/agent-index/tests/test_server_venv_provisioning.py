"""Native host stacks live only in the required, slot-owned server sibling."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

PLUGIN = Path(__file__).resolve().parents[1]


def _read_scripts() -> tuple[str, str]:
    ps = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    return ps, sh


def test_server_venv_provisioning_functions_exist() -> None:
    ps, sh = _read_scripts()
    assert "function Install-ServerVenv {" in ps
    assert "_install_server_venv() {" in sh


def test_server_venv_path_matches_the_resolver_convention() -> None:
    """The installer must provision to exactly the sibling path
    ``config.server_venv_python()`` resolves -- a ``server`` subdirectory of
    the current runtime slot, NOT the effort's original (corrected)
    ``.venv-server`` naming."""
    ps, sh = _read_scripts()
    ps_fn = ps.split("function Install-ServerVenv {", 1)[1].split(
        "\nfunction Install-Runtime {", 1
    )[0]
    sh_fn = sh.split("_install_server_venv() {", 1)[1].split(
        "\n_ensure_runtime() {", 1
    )[0]
    assert "Join-Path $VenvDir 'server'" in ps_fn
    assert '"$VENV_DIR/server"' in sh_fn
    assert ".venv-server" not in ps_fn
    assert ".venv-server" not in sh_fn


def test_server_venv_provisioning_is_host_role_only() -> None:
    ps, sh = _read_scripts()
    ps_fn = ps.split("function Install-ServerVenv {", 1)[1].split(
        "\nfunction Install-Runtime {", 1
    )[0]
    sh_fn = sh.split("_install_server_venv() {", 1)[1].split(
        "\n_ensure_runtime() {", 1
    )[0]
    assert "-ne 'host'" in ps_fn or "!= 'host'" in ps_fn
    assert '!= "host"' in sh_fn


def test_server_venv_installs_store_and_server_extras() -> None:
    ps, sh = _read_scripts()
    ps_fn = ps.split("function Install-ServerVenv {", 1)[1].split(
        "\nfunction Install-Runtime {", 1
    )[0]
    sh_fn = sh.split("_install_server_venv() {", 1)[1].split(
        "\n_ensure_runtime() {", 1
    )[0]
    assert "$PluginDir[store,server]" in ps_fn
    assert '${PLUGIN_DIR}[store,server]' in sh_fn


def test_failed_server_venv_prevents_host_activation() -> None:
    ps, sh = _read_scripts()
    ps_fn = ps.split("function Install-ServerVenv {", 1)[1].split(
        "\nfunction Install-Runtime {", 1
    )[0]
    sh_fn = sh.split("_install_server_venv() {", 1)[1].split(
        "\n_ensure_runtime() {", 1
    )[0]
    ps_health = ps.split("function Test-IndexServerVenv {", 1)[1].split(
        "\nfunction Install-ServerVenv {", 1
    )[0]
    sh_health = sh.split("_test_index_server_venv() {", 1)[1].split(
        "\n_install_server_venv() {", 1
    )[0]
    assert "return $false" in ps_fn
    assert "return 1" in sh_fn
    assert "Test-IndexServerVenv -Dir $serverVenvDir -Python $serverVenvPython" in ps_fn
    assert '_test_index_server_venv "$server_venv_dir" "$server_venv_python"' in sh_fn
    assert "import fastapi, uvicorn, numpy, pyarrow, lancedb; import agent_index.server" in ps_health
    assert "import fastapi, uvicorn, numpy, pyarrow, lancedb; import agent_index.server" in sh_health
    assert "Test-RuntimeOrigin -Python $Python -Slot $Dir" in ps_health
    assert '_runtime_origin_under "$python" "$dir"' in sh_health
    assert "Required host runtime failed provisioning -- not activating" in ps
    assert "Required host runtime failed provisioning -- not activating" in sh


def test_native_primary_runtime_is_base_only() -> None:
    ps, sh = _read_scripts()
    ps_runtime = ps.split("function Install-Runtime {", 1)[1].split(
        "\nfunction Write-Manifest {", 1
    )[0]
    sh_runtime = sh.split("_ensure_runtime() {", 1)[1].split(
        "\n_write_manifest() {", 1
    )[0]
    assert "$PluginDir[store,server]" not in ps_runtime
    assert "${PLUGIN_DIR}[store,server]" not in sh_runtime
    assert '$pkgSpec = "$PluginDir"' in ps_runtime
    assert 'local pkg="$PLUGIN_DIR"' in sh_runtime


def test_server_preinstalls_all_local_base_libraries_for_pip() -> None:
    ps, sh = _read_scripts()
    assert "@('zdd', 'agent-procutil', 'dropin-registry')" in ps
    assert "for lib_name in zdd agent-procutil dropin-registry" in sh


def test_server_venv_provisioning_is_called_after_the_main_package_install() -> None:
    ps, sh = _read_scripts()
    ps_runtime = ps.split("function Install-Runtime {", 1)[1].split(
        "\nfunction Write-Manifest {", 1
    )[0]
    sh_runtime = sh.split("_ensure_runtime() {", 1)[1].split(
        "\n_write_manifest() {", 1
    )[0]
    after_ps = ps_runtime.split("Write-Ok 'Package installed: agent-index'", 1)[1]
    after_sh = sh_runtime.split("_ok 'Package installed: agent-index'", 1)[1]
    assert "Install-ServerVenv -InstallRole $installRole" in after_ps
    assert "Publish-IndexRuntime" in after_ps.split(
        "Install-ServerVenv -InstallRole $installRole", 1
    )[1]
    assert '_install_server_venv "$install_role"' in after_sh
    assert "deploy_binstub" in after_sh.split(
        '_install_server_venv "$install_role"', 1
    )[1]


def test_server_venv_prefers_signed_python_copies_mode_before_uv_fallback() -> None:
    """Keep the Windows signed-managed preference before resilient UV creation."""
    ps, _sh = _read_scripts()
    ps_fn = ps.split("function Install-ServerVenv {", 1)[1].split(
        "\nfunction Install-Runtime {", 1
    )[0]
    assert "New-IndexVenv -Dir $serverVenvDir -Python $serverVenvPython" in ps_fn
    shared = ps.split("function New-IndexVenv {", 1)[1].split(
        "\nfunction Install-ServerVenv {", 1
    )[0]
    signed_idx = shared.index("Get-InstallerManagedSignedBasePython")
    copies_idx = shared.index("@('-I', '-B', '-m', 'venv', '--copies', $Dir)")
    uv_idx = shared.index("Invoke-UvVenvResilient")
    assert signed_idx < copies_idx < uv_idx
    assert "Test-IndexVenv -Dir $Dir -Python $Python" in shared
    assert "Get-SignedBasePython" not in shared


@pytest.mark.parametrize(
    "case,role,expected,library_count",
    [
        ("client", "client", True, 0),
        ("creation-failed", "host", False, 0),
        ("missing-library", "host", False, 2),
        ("package-failed", "host", False, 3),
    ],
)
def test_real_powershell_server_provisioning_outcomes(
    tmp_path: Path, case: str, role: str, expected: bool, library_count: int,
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    ps, _sh = _read_scripts()
    function = "function Install-ServerVenv {" + ps.split(
        "function Install-ServerVenv {", 1
    )[1].split("\nfunction Install-Runtime {", 1)[0]
    script = f"""
$ErrorActionPreference = 'Stop'
$case = '{case}'
$VenvDir = '{tmp_path}'
$PluginDir = '{tmp_path}'
$script:UvCommand = 'fixture-uv'
$script:Libraries = @()
function Write-Skip {{ param($Message) }}
function Write-Warn {{ param($Message) [Console]::Error.WriteLine($Message) }}
function Write-Ok {{ param($Message) }}
function Remove-ConsoleTrampolines {{ param($VenvDir) }}
function New-IndexVenv {{ param($Dir, $Python, $PythonCmd) return $case -ne 'creation-failed' }}
function Resolve-VendoredLib {{
    param($LibName)
    if ($case -eq 'missing-library' -and $LibName -eq 'dropin-registry') {{ return $null }}
    $script:Libraries += $LibName
    return "fixture-lib-$LibName"
}}
function Invoke-IndexUvPipInstall {{
    $global:LASTEXITCODE = 0
    if ($case -eq 'package-failed' -and ($args -join ' ') -match '\\[store,server\\]') {{
        $global:LASTEXITCODE = 9
    }}
}}
{function}
$ok = Install-ServerVenv -InstallRole '{role}' -PythonCmd 'fixture-python'
@{{ok = $ok; libraries = @($script:Libraries)}} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        [pwsh, "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
        check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["ok"] is expected
    assert len(outcome["libraries"]) == library_count


def test_agent_index_declares_fitting_installer_deadline_across_manifest_and_scripts() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    declared = manifest["installerDeadlineSeconds"]
    assert declared == 900
    ps, sh = _read_scripts()
    assert f"AGENT_INDEX_INSTALL_DEADLINE_SEC = '{declared}'" in ps
    assert "$script:InstallerWatchdogDefaultApplied = $true" in ps
    assert f"AGENT_INDEX_INSTALL_DEADLINE_SEC={declared}" in sh
    assert "COPILOT_PLUGIN_INSTALL_DEADLINE_SEC" in ps and "COPILOT_PLUGIN_INSTALL_DEADLINE_SEC" in sh


@pytest.mark.parametrize(
    "case,expected_exit,expected_attempts,expected_warnings",
    [
        ("transient-recovers", 0, 3, 2),
        ("transient-exhausted", 2, 4, 3),
        ("non-metadata-404", 2, 1, 0),
        ("non-404-error", 2, 1, 0),
    ],
)
def test_powershell_uv_pip_install_retries_transient_wheel_metadata_404_and_fails_fast_otherwise(
    case: str, expected_exit: int, expected_attempts: int, expected_warnings: int,
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    ps, _sh = _read_scripts()
    fn = "function Invoke-IndexUvPipInstall {" + ps.split(
        "function Invoke-IndexUvPipInstall {", 1
    )[1].split("\nfunction Test-IndexVenv {", 1)[0]
    script = f"""
$ErrorActionPreference = 'Stop'
$case = '{case}'
$script:UvCommand = 'fixture-uv'
$script:IndexMetadata404RetryDelays = @(0, 0, 0)
$script:Attempts = 0
$script:Warnings = @()
function Write-Warn {{ param([string]$Msg) $script:Warnings += $Msg }}
function Invoke-UvPipInstallResilient {{
    param([string]$UvCommand, [string[]]$Arguments)
    $script:Attempts++
    if ($case -eq 'transient-recovers') {{
        if ($script:Attempts -lt 3) {{
            return [pscustomobject]@{{
                ExitCode = 2
                Output = 'Failed to fetch: https://feed.example/lancedb-0.42.1-cp311-abi3-win_amd64.whl.metadata`nCaused by: HTTP status client error (404 Not Found) for url (https://feed.example/lancedb-0.42.1-cp311-abi3-win_amd64.whl.metadata)'
            }}
        }}
        return [pscustomobject]@{{ ExitCode = 0; Output = 'Installed lancedb' }}
    }}
    if ($case -eq 'transient-exhausted') {{
        return [pscustomobject]@{{
            ExitCode = 2
            Output = 'HTTP status client error (404 Not Found) for url (https://feed.example/pyarrow-18.0.0.whl.metadata)'
        }}
    }}
    if ($case -eq 'non-metadata-404') {{
        return [pscustomobject]@{{
            ExitCode = 2
            Output = 'HTTP status client error (404 Not Found) for url (https://feed.example/simple/nonexistent-pkg/)'
        }}
    }}
    return [pscustomobject]@{{
        ExitCode = 2
        Output = 'HTTP status server error (500 Internal Server Error) for url (https://feed.example/lancedb-0.42.1.whl.metadata)'
    }}
}}
{fn}
$null = Invoke-IndexUvPipInstall --python fixture-python 'fixture[store,server]'
@{{ exitCode = $LASTEXITCODE; attempts = $script:Attempts; warnings = $script:Warnings.Count }} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        [pwsh, "-NoProfile", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", timeout=25, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["exitCode"] == expected_exit
    assert outcome["attempts"] == expected_attempts
    assert outcome["warnings"] == expected_warnings


@pytest.mark.parametrize(
    "case,expected_exit,expected_attempts,expected_warnings",
    [
        ("transient-recovers", 0, 3, 2),
        ("transient-exhausted", 2, 4, 3),
        ("non-metadata-404", 2, 1, 0),
        ("non-404-error", 2, 1, 0),
    ],
)
def test_posix_uv_pip_install_retries_transient_wheel_metadata_404_and_fails_fast_otherwise(
    tmp_path: Path, case: str, expected_exit: int, expected_attempts: int, expected_warnings: int,
) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")
    _ps, sh = _read_scripts()
    fn = "_uv_pip_install() {" + sh.split(
        "_uv_pip_install() {", 1
    )[1].split("\n# Mirror pip's configured index", 1)[0]
    attempts_file = tmp_path / "attempts"
    warnings_file = tmp_path / "warnings"
    script = f"""
set -uo pipefail
UV_COMMAND=fixture-uv
_INDEX_METADATA_404_RETRY_DELAYS=(0 0 0)
ATTEMPTS_FILE='{attempts_file}'
WARNINGS_FILE='{warnings_file}'
CASE='{case}'
_warn() {{ printf '%s\\n' "$*" >> "$WARNINGS_FILE"; }}
invoke_uv_pip_install_resilient() {{
    local n=0
    if [[ -f "$ATTEMPTS_FILE" ]]; then n="$(cat "$ATTEMPTS_FILE")"; fi
    n=$((n + 1))
    printf '%s' "$n" > "$ATTEMPTS_FILE"
    case "$CASE" in
        transient-recovers)
            if [[ "$n" -lt 3 ]]; then
                printf '%s\\n' 'HTTP status client error (404 Not Found) for url (https://feed.example/lancedb-0.42.1.whl.metadata)' >&2
                return 2
            fi
            printf '%s\\n' 'Installed lancedb'
            return 0
            ;;
        transient-exhausted)
            printf '%s\\n' 'HTTP status client error (404 Not Found) for url (https://feed.example/pyarrow-18.0.0.whl.metadata)' >&2
            return 2
            ;;
        non-metadata-404)
            printf '%s\\n' 'HTTP status client error (404 Not Found) for url (https://feed.example/simple/nonexistent-pkg/)' >&2
            return 2
            ;;
        *)
            printf '%s\\n' 'HTTP status server error (500 Internal Server Error) for url (https://feed.example/lancedb-0.42.1.whl.metadata)' >&2
            return 2
            ;;
    esac
}}
{fn}
rc=0
_uv_pip_install --python fixture-python 'fixture[store,server]' >/dev/null 2>&1 || rc=$?
exit "$rc"
"""
    result = subprocess.run(
        [bash, "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=25, check=False,
    )
    assert result.returncode == expected_exit
    assert int(attempts_file.read_text(encoding="utf-8")) == expected_attempts
    warnings = warnings_file.read_text(encoding="utf-8").splitlines() if warnings_file.exists() else []
    assert len(warnings) == expected_warnings


def test_server_venv_emits_phase_progress_steps(tmp_path: Path) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    ps, _sh = _read_scripts()
    fn = "function Install-ServerVenv {" + ps.split(
        "function Install-ServerVenv {", 1
    )[1].split("\nfunction Install-Runtime {", 1)[0]
    script = f"""
$ErrorActionPreference = 'Stop'
$VenvDir = '{tmp_path}'
$PluginDir = '{tmp_path}'
$script:UvCommand = 'fixture-uv'
$script:Steps = @()
function Write-Step {{ param([string]$Msg) $script:Steps += $Msg }}
function Write-Skip {{ param($Msg) }}
function Write-Warn {{ param($Msg) }}
function Write-Ok {{ param($Msg) }}
function Remove-ConsoleTrampolines {{ param($VenvDir) }}
function New-IndexVenv {{ param($Dir, $Python, $PythonCmd) return $true }}
function Resolve-VendoredLib {{ param($LibName) return "fixture-lib-$LibName" }}
function Invoke-IndexUvPipInstall {{ $global:LASTEXITCODE = 0 }}
function Test-IndexServerVenv {{ param($Dir, $Python) return $true }}
{fn}
$ok = Install-ServerVenv -InstallRole 'host' -PythonCmd 'fixture-python'
@{{ ok = $ok; steps = @($script:Steps) }} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        [pwsh, "-NoProfile", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", timeout=25, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["ok"] is True
    assert outcome["steps"] == [
        "Server venv: preparing virtual environment",
        "Server venv: installing vendored libraries",
        "Server venv: installing [store,server] dependencies",
        "Server venv: validating host health",
    ]


def test_server_venv_streams_retry_warning_before_next_attempt_posix(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")
    _ps, sh = _read_scripts()
    uv_fn = "_uv_pip_install() {" + sh.split(
        "_uv_pip_install() {", 1
    )[1].split("\n# Mirror pip's configured index", 1)[0]
    srv_fn = "_install_server_venv() {" + sh.split(
        "_install_server_venv() {", 1
    )[1].split("\n_with_index_advisory_lock()", 1)[0]
    stderr_log = tmp_path / "live.stderr"
    events_log = tmp_path / "events.log"
    attempts_file = tmp_path / "attempts"
    uv_bin = tmp_path / "uv"
    uv_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    uv_bin.chmod(0o755)
    script = f"""
set -euo pipefail
export PATH='{tmp_path}':"$PATH"
UV_COMMAND='{uv_bin}'
VENV_DIR='{tmp_path / "venv"}'
PLUGIN_DIR='{tmp_path / "plugin"}'
_INDEX_METADATA_404_RETRY_DELAYS=(0 0)
_skip() {{ :; }}; _ok() {{ :; }}; _step() {{ :; }}
_warn() {{ printf 'WARN: %s\\n' "$*" >&2; }}
_new_index_venv() {{ return 0; }}
_resolve_vendored_lib() {{ printf '%s\\n' "$PLUGIN_DIR/libs/$1"; }}
_test_index_server_venv() {{ return 0; }}
invoke_uv_pip_install_resilient() {{
    local spec="${{@: -1}}"
    if [[ "$spec" != *'[store,server]' ]]; then
        return 0
    fi
    local n=0
    if [[ -f '{attempts_file}' ]]; then n="$(cat '{attempts_file}')"; fi
    n=$((n + 1))
    printf '%s' "$n" > '{attempts_file}'
    if [[ "$n" -eq 2 ]]; then
        if grep -q 'transient HTTP 404 on .whl.metadata' '{stderr_log}'; then
            printf 'warning-observed-before-attempt-2\\n' >> '{events_log}'
        fi
        return 0
    fi
    printf '%s\\n' 'HTTP status client error (404 Not Found) for url (https://feed.example/lancedb-0.42.1.whl.metadata)' >&2
    return 2
}}
{uv_fn}
{srv_fn}
_install_server_venv host 2>'{stderr_log}'
"""
    result = subprocess.run(
        [bash, "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=25, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "warning-observed-before-attempt-2" in events_log.read_text(encoding="utf-8")
    assert "transient HTTP 404 on .whl.metadata" in stderr_log.read_text(encoding="utf-8")


def test_server_venv_emits_retry_warning_before_next_attempt_powershell(tmp_path: Path) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    ps, _sh = _read_scripts()
    uv_fn = "function Invoke-IndexUvPipInstall {" + ps.split(
        "function Invoke-IndexUvPipInstall {", 1
    )[1].split("\nfunction Test-IndexVenv {", 1)[0]
    srv_fn = "function Install-ServerVenv {" + ps.split(
        "function Install-ServerVenv {", 1
    )[1].split("\nfunction Install-Runtime {", 1)[0]
    script = f"""
$ErrorActionPreference = 'Stop'
$VenvDir = '{tmp_path}'
$PluginDir = '{tmp_path}'
$script:UvCommand = 'fixture-uv'
$script:IndexMetadata404RetryDelays = @(0, 0)
$script:StoreAttempts = 0
$script:Warnings = @()
$script:WarnedBeforeSecondAttempt = $false
function Write-Step {{ param($Msg) }}
function Write-Skip {{ param($Msg) }}
function Write-Ok {{ param($Msg) }}
function Write-Warn {{ param([string]$Msg) $script:Warnings += $Msg }}
function Remove-ConsoleTrampolines {{ param($VenvDir) }}
function New-IndexVenv {{ param($Dir, $Python, $PythonCmd) return $true }}
function Resolve-VendoredLib {{ param($LibName) return "fixture-lib-$LibName" }}
function Test-IndexServerVenv {{ param($Dir, $Python) return $true }}
function Invoke-UvPipInstallResilient {{
    param([string]$UvCommand, [string[]]$Arguments)
    if (($Arguments -join ' ') -notmatch '\\[store,server\\]') {{
        return [pscustomobject]@{{ ExitCode = 0; Output = '' }}
    }}
    $script:StoreAttempts++
    if ($script:StoreAttempts -eq 1) {{
        return [pscustomobject]@{{
            ExitCode = 2
            Output = 'HTTP status client error (404 Not Found) for url (https://feed.example/lancedb-0.42.1.whl.metadata)'
        }}
    }}
    if ($script:Warnings -match 'transient HTTP 404 on \\.whl\\.metadata') {{
        $script:WarnedBeforeSecondAttempt = $true
    }}
    return [pscustomobject]@{{ ExitCode = 0; Output = 'Installed' }}
}}
{uv_fn}
{srv_fn}
$ok = Install-ServerVenv -InstallRole 'host' -PythonCmd 'fixture-python'
@{{
    ok = $ok
    attempts = $script:StoreAttempts
    warnedBeforeSecond = $script:WarnedBeforeSecondAttempt
    warningCount = $script:Warnings.Count
}} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        [pwsh, "-NoProfile", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", timeout=25, check=False,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["ok"] is True
    assert outcome["attempts"] == 2
    assert outcome["warnedBeforeSecond"] is True
    assert outcome["warningCount"] == 1
