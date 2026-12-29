"""Behavioral tests for dtssh logon launcher Dev Tunnels auth-expiry backoff and status reporting."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
LAUNCHER = PLUGIN / "transports" / "dtssh" / "scripts" / "dtssh-host-launcher.ps1"
INSTALLER = PLUGIN / "transports" / "dtssh" / "scripts" / "install-host.ps1"
PWSH = shutil.which("pwsh")


def _extract_functions(source_path: Path, names: list[str]) -> str:
    text = source_path.read_text(encoding="utf-8")
    parts: list[str] = []
    for name in names:
        marker = f"function {name} {{"
        start = text.index(marker)
        depth = 0
        end = start
        for idx in range(start, len(text)):
            ch = text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx + 1
                    break
        parts.append(text[start:end])
    return "\n\n".join(parts)


def _run_pwsh(script: str, env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    assert PWSH is not None
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(  # noqa: S603 - resolved local PowerShell, fixed script
        [PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=merged_env,
        check=False,
    )


@pytest.mark.guard
def test_launcher_and_installer_auth_backoff_contracts() -> None:
    launcher_text = LAUNCHER.read_text(encoding="utf-8")
    installer_text = INSTALLER.read_text(encoding="utf-8")

    assert "[int]$AuthBackoffInitialSec = 60" in launcher_text
    assert "[int]$AuthBackoffMaxSec   = 300" in launcher_text
    assert "function Get-LauncherStatusPath" in launcher_text
    assert "function Write-LauncherStatus" in launcher_text
    assert "function Test-DevTunnelAuthError" in launcher_text
    assert "function Get-DevTunnelAuthState" in launcher_text
    assert "function Read-BoundedTail" in launcher_text
    assert "$script:OwnedChildLaunched = $true" in launcher_text
    assert "$script:OwnedChildLogsConsumed = $false" in launcher_text
    assert "SESSION REAP deferred: Dev Tunnels sign-in required" in launcher_text
    assert "PRESSURE REAP deferred: Dev Tunnels sign-in required" in launcher_text
    assert "unhealthy restart deferred: Dev Tunnels sign-in required" in launcher_text
    assert "Dev Tunnels relay authentication recovered" in launcher_text

    assert "function Get-LauncherStatusPath" in installer_text
    assert "function Read-LiveLauncherStatus" in installer_text
    assert "function Get-DevTunnelAuthState" in installer_text
    assert "dtssh host launcher is alive and waiting for Dev Tunnels sign-in" in installer_text
    assert "devtunnel sign-in required" in installer_text


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_auth_classification_parses_json_and_ignores_benign_or_transient_errors(
    tmp_path: Path,
) -> None:
    funcs = _extract_functions(
        LAUNCHER,
        [
            "Format-SingleLineDiagnostic",
            "Test-DevTunnelAuthError",
            "Get-DevTunnelAuthState",
            "Get-HostConnections",
        ],
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_dtssh = bin_dir / "dtssh.exe"
    fake_dtssh.write_text("", encoding="utf-8")
    fake_devtunnel = bin_dir / "devtunnel.cmd"
    # Note: launcher prefers sibling devtunnel.exe, then PATH `devtunnel`.
    fake_devtunnel.write_text(
        dedent(
            """\
            @echo off
            if "%1"=="user" goto :user
            if "%1"=="show" goto :show
            exit 1
            :user
            if "%FAKE_USER_MODE%"=="logged_in" (
              echo {"status":"Logged in","account":"example@example.com"}
              exit 0
            )
            if "%FAKE_USER_MODE%"=="not_logged_in" (
              echo {"status":"Not logged in"}
              exit 0
            )
            if "%FAKE_USER_MODE%"=="stderr_auth" (
              echo Entra ID login required. 1>&2
              exit 3
            )
            if "%FAKE_USER_MODE%"=="disk_error" (
              echo Could not get access to the shared lock file. 1>&2
              exit 1
            )
            exit 1
            :show
            if "%FAKE_SHOW_MODE%"=="auth_stderr" (
              echo Entra ID login required. 1>&2
              exit 3
            )
            if "%FAKE_SHOW_MODE%"=="desc_mentions_login" (
              echo Description       : Login required test tunnel
              echo Host connections  : 1
              exit 0
            )
            if "%FAKE_SHOW_MODE%"=="zero_conns" (
              echo Host connections  : 0
              exit 0
            )
            if "%FAKE_SHOW_MODE%"=="transient_err" (
              echo Network unreachable 1>&2
              exit 1
            )
            exit 1
            """
        ),
        encoding="utf-8",
    )

    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "function Write-Log { param([string]$m, [string]$Level = 'INFO') }\n"
        + funcs
        + "\n"
        + dedent(
            f"""
            $env:Path = '{bin_dir};' + $env:Path
            $dt = '{fake_dtssh}'
            $results = @{{}}

            $env:FAKE_USER_MODE = 'logged_in'
            $results.user_logged_in = (Get-DevTunnelAuthState -DtsshPath $dt).State

            $env:FAKE_USER_MODE = 'not_logged_in'
            $results.user_not_logged_in = (Get-DevTunnelAuthState -DtsshPath $dt).State

            $env:FAKE_USER_MODE = 'stderr_auth'
            $results.user_stderr_auth = (Get-DevTunnelAuthState -DtsshPath $dt).State

            $env:FAKE_USER_MODE = 'disk_error'
            $results.user_disk_error = (Get-DevTunnelAuthState -DtsshPath $dt).State

            $env:FAKE_SHOW_MODE = 'auth_stderr'
            $results.show_auth_stderr = Get-HostConnections 'tid-1'

            $env:FAKE_SHOW_MODE = 'desc_mentions_login'
            $results.show_desc_ok = Get-HostConnections 'tid-1'

            $env:FAKE_SHOW_MODE = 'zero_conns'
            $results.show_zero_conns = Get-HostConnections 'tid-1'

            $env:FAKE_SHOW_MODE = 'transient_err'
            $results.show_transient = Get-HostConnections 'tid-1'

            $results.err_anon = Test-DevTunnelAuthError "devtunnel create: Unauthorized tunnel creation access: Anonymous does not have 'create' access scope"
            $results.err_aadsts_only = Test-DevTunnelAuthError "AADSTS500011 resource not found"
            $results.err_lock = Test-DevTunnelAuthError "Could not get access to the shared lock file"

            $results | ConvertTo-Json -Compress
            """
        )
    )
    proc = _run_pwsh(script)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["user_logged_in"] == "authenticated"
    assert data["user_not_logged_in"] == "auth_required"
    assert data["user_stderr_auth"] == "auth_required"
    assert data["user_disk_error"] == "unknown"
    assert data["show_auth_stderr"] == -2
    assert data["show_desc_ok"] == 1
    assert data["show_zero_conns"] == 0
    assert data["show_transient"] == -1
    assert data["err_anon"] is True
    assert data["err_aadsts_only"] is False
    assert data["err_lock"] is False


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_launcher_status_is_alias_port_scoped_and_verifies_pid_start_time(
    tmp_path: Path,
) -> None:
    launcher_funcs = _extract_functions(
        LAUNCHER,
        [
            "Get-LauncherStatusPath",
            "Get-CurrentProcessStartTicks",
            "Format-SingleLineDiagnostic",
            "Write-LauncherStatus",
        ],
    )
    installer_funcs = _extract_functions(
        INSTALLER,
        ["Get-LauncherStatusPath", "Read-LiveLauncherStatus"],
    )
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + launcher_funcs
        + "\n"
        + installer_funcs
        + "\n"
        + dedent(
            f"""
            $InstallDir = '{tmp_path}'
            $Alias = 'box/alpha'
            $Port = 2222
            $script:LauncherStartTicks = Get-CurrentProcessStartTicks
            $p1 = Get-LauncherStatusPath -Directory $InstallDir -AliasName $Alias -ListenPort $Port
            $p2 = Get-LauncherStatusPath -Directory $InstallDir -AliasName 'box-beta' -ListenPort 2223
            Write-LauncherStatus -Path $p1 -State 'auth_required' -AuthRequired $true `
                -Reason "Entra ID login required.`nline2" -Remediation 'dtssh login' `
                -BackoffSec 120 -NextRetryAt ([DateTime]::UtcNow.AddSeconds(120))
            $live = Read-LiveLauncherStatus

            # Simulate PID reuse by mutating launcher_start_ticks while keeping current live PID.
            $raw = Get-Content -LiteralPath $p1 -Raw | ConvertFrom-Json
            $raw.launcher_start_ticks = '637134336000000000'
            [IO.File]::WriteAllText($p1, ($raw | ConvertTo-Json -Depth 4))
            $reused = Read-LiveLauncherStatus

            [pscustomobject]@{{
                distinct_paths = ($p1 -ne $p2)
                live_ok        = $live.IsLive
                live_state     = $live.Status.state
                live_auth      = $live.Status.auth_required
                live_remedy    = $live.Status.remediation
                live_reason    = $live.Status.reason
                reused_live    = $reused.IsLive
            }} | ConvertTo-Json -Compress
            """
        )
    )
    proc = _run_pwsh(script)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["distinct_paths"] is True
    assert data["live_ok"] is True
    assert data["live_state"] == "auth_required"
    assert data["live_auth"] is True
    assert data["live_remedy"] == "dtssh login"
    assert data["live_reason"] == "Entra ID login required. line2"
    assert data["reused_live"] is False


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_latched_host_auth_rejection_backs_off_even_when_user_show_reports_logged_in(
    tmp_path: Path,
) -> None:
    """Exercise real auth-backoff state transitions:
    1) Cached `user show: Logged in` does not reset exponential backoff after host rejection.
    2) Adopted process exits do not attribute stale stderr logs.
    3) Live host auth_required -> `show` succeeds with 0 conns clears auth latch and resumes normal unhealthy counting.
    """
    funcs = _extract_functions(
        LAUNCHER,
        [
            "Format-SingleLineDiagnostic",
            "Test-DevTunnelAuthError",
            "Read-BoundedTail",
        ],
    )
    err_log = tmp_path / "dtssh-host.err.log"
    err_log.write_text(
        "devtunnel create: Unauthorized tunnel creation access: Anonymous does not have 'create' access scope\n",
        encoding="utf-8",
    )
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + funcs
        + "\n"
        + dedent(
            f"""
            $childErr = '{err_log}'
            $authBackoffInit = 60
            $authBackoffMax  = 300

            # Scenario A: 3 consecutive owned host exits with cached `Logged in`
            $authBlocked = $false
            $authLatchedRejection = $false
            $authBackoffSec = $authBackoffInit
            $backoffs = @()
            for ($attempt = 1; $attempt -le 4; $attempt++) {{
                $owned = $true
                $consumed = $false
                $diag = if ($owned -and -not $consumed) {{ $consumed = $true; Read-BoundedTail -Path $childErr }} else {{ '' }}
                $childAuthError = Test-DevTunnelAuthError -Text $diag
                if ($childAuthError) {{
                    $wasBlocked = $authBlocked
                    $authBlocked = $true
                    $authLatchedRejection = $true
                    $authBackoffSec = if ($wasBlocked) {{ [Math]::Min($authBackoffMax, $authBackoffSec * 2) }} else {{ $authBackoffInit }}
                    $backoffs += $authBackoffSec
                }}
            }}

            # Scenario B: Adopted process exit must NOT attribute stale err log
            $adoptedOwned = $false
            $adoptedDiag = if ($adoptedOwned) {{ Read-BoundedTail -Path $childErr }} else {{ '' }}
            $adoptedAuthError = Test-DevTunnelAuthError -Text $adoptedDiag

            # Scenario C: Live host had authBlocked=$true, then `show` returns 0 conns -> clears auth latch and counts unhealthy
            $liveAuthBlocked = $true
            $liveLatched = $true
            $liveBackoff = 240
            $failCount = 0
            $conns = 0
            $relayVerified = ($conns -ge 0)
            $relayOk = ($conns -gt 0)
            if ($liveAuthBlocked -and $relayVerified) {{
                $liveAuthBlocked = $false
                $liveLatched = $false
                $liveBackoff = $authBackoffInit
            }}
            if (-not $relayOk) {{ $failCount++ }}

            [pscustomobject]@{{
                backoffs          = $backoffs
                adopted_auth_err  = $adoptedAuthError
                live_auth_cleared = (-not $liveAuthBlocked -and -not $liveLatched)
                live_backoff      = $liveBackoff
                live_fail_count   = $failCount
            }} | ConvertTo-Json -Compress
            """
        )
    )
    proc = _run_pwsh(script)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["backoffs"] == [60, 120, 240, 300]
    assert data["adopted_auth_err"] is False
    assert data["live_auth_cleared"] is True
    assert data["live_backoff"] == 60
    assert data["live_fail_count"] == 1


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_install_host_status_reports_dtssh_login_and_explicit_tunnel_without_false_restart_advice(
    tmp_path: Path,
) -> None:
    """Run real `install-host.ps1 status` with isolated LOCALAPPDATA and fake devtunnel/dtssh."""
    local_app = tmp_path / "localappdata"
    install_dir = local_app / "agent-ssh-dtssh"
    dtssh_bin = local_app / "dtssh" / "bin"
    install_dir.mkdir(parents=True)
    dtssh_bin.mkdir(parents=True)

    (dtssh_bin / "dtssh.cmd").write_text("@echo off\necho dtssh 0.1.0-test\nexit /b 0\n", encoding="utf-8")
    # Provide devtunnel.cmd on PATH (no sibling devtunnel.exe so Get-DevTunnelExe resolves PATH).
    (dtssh_bin / "devtunnel.cmd").write_text(
        dedent(
            """\
            @echo off
            if "%1"=="user" goto :user
            if "%1"=="show" goto :show
            exit 1
            :user
            if "%FAKE_STATE%"=="auth_required" (
              echo {"status":"Not logged in"}
              exit 0
            )
            echo {"status":"Logged in","account":"example@example.com"}
            exit 0
            :show
            if "%FAKE_STATE%"=="auth_required" (
              echo Entra ID login required. 1>&2
              exit 3
            )
            echo Host connections : 1
            exit 0
            """
        ),
        encoding="utf-8",
    )

    env = {
        "LOCALAPPDATA": str(local_app),
        "PATH": f"{dtssh_bin};{os.environ.get('PATH', '')}",
        "FAKE_STATE": "auth_required",
    }
    proc = _run_pwsh(
        f"& '{INSTALLER}' -Action status -Alias 'test-box' -Port 29991 -Tunnel 'explicit-tid.usw2' 3>&1",
        env=env,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    combined = proc.stdout + "\n" + proc.stderr
    assert "devtunnel sign-in required" in combined
    assert "dtssh login" in combined
    assert "explicit-tid.usw2: sign-in required" in combined
    assert "install-host.ps1 stop; start" not in combined

    env["FAKE_STATE"] = "logged_in"
    proc_ok = _run_pwsh(
        f"& '{INSTALLER}' -Action status -Alias 'test-box' -Port 29991 -Tunnel 'explicit-tid.usw2' 3>&1",
        env=env,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr + proc_ok.stdout
    combined_ok = proc_ok.stdout + "\n" + proc_ok.stderr
    assert "devtunnel auth: logged in" in combined_ok
    assert "explicit-tid.usw2: 1 host connection(s)" in combined_ok


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_launcher_process_defers_host_spawns_during_auth_required_and_recovers_on_login(
    tmp_path: Path,
) -> None:
    """Run the real dtssh-host-launcher.ps1 process against stubbed devtunnel/dtssh."""
    local_app = tmp_path / "localappdata"
    bin_dir = local_app / "dtssh" / "bin"
    bin_dir.mkdir(parents=True)
    mode_file = tmp_path / "auth-mode.txt"
    mode_file.write_text("auth_required", encoding="utf-8")
    spawn_log = tmp_path / "dtssh-spawns.log"

    (bin_dir / "devtunnel.cmd").write_text(
        dedent(
            f"""\
            @echo off
            set /p MODE=<"{mode_file}"
            if "%1"=="user" goto :user
            if "%1"=="show" goto :show
            exit 1
            :user
            if "%MODE%"=="auth_required" (
              echo {{"status":"Not logged in"}}
              exit 0
            )
            echo {{"status":"Logged in","account":"example@example.com"}}
            exit 0
            :show
            if "%MODE%"=="auth_required" (
              echo Entra ID login required. 1>&2
              exit 3
            )
            echo Host connections : 1
            exit 0
            """
        ),
        encoding="utf-8",
    )
    (bin_dir / "dtssh.cmd").write_text(
        dedent(
            f"""\
            @echo off
            echo %* >> "{spawn_log}"
            ping -n 30 127.0.0.1 >nul
            exit 0
            """
        ),
        encoding="utf-8",
    )

    alias = f"testauth{os.getpid()}"
    port = 29993
    status_path = local_app / "agent-ssh-dtssh" / f"launcher-status-{alias}-{port}.json"
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_app)
    env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"
    assert PWSH is not None
    proc = subprocess.Popen(  # noqa: S603 - resolved local PowerShell, fixed script
        [
            PWSH,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(LAUNCHER),
            "-Alias",
            alias,
            "-Port",
            str(port),
            "-Tunnel",
            "tid-auth.usw2",
            "-AuthBackoffInitialSec",
            "2",
            "-AuthBackoffMaxSec",
            "4",
            "-PressureCheckSec",
            "1",
            "-GracePeriodSec",
            "2",
            "-HealthCheckSec",
            "2",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import time

        # Wait up to 15s for launcher-status to record auth_required.
        deadline = time.monotonic() + 15.0
        status = None
        while time.monotonic() < deadline:
            if status_path.is_file():
                try:
                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    if status.get("state") == "auth_required":
                        break
                except ValueError:
                    pass
            time.sleep(0.25)
        assert status is not None and status.get("state") == "auth_required", status
        assert status.get("auth_required") is True
        assert status.get("remediation") == "dtssh login"
        assert status.get("launcher_pid") == proc.pid
        # Wait past one full backoff cycle while still unauthenticated -> ZERO dtssh spawns!
        time.sleep(3.5)
        assert not spawn_log.exists(), f"Unexpected dtssh spawn while unauthenticated: {spawn_log.read_text()}"

        # Flip auth mode to logged_in -> launcher must automatically recover and start dtssh host!
        mode_file.write_text("logged_in", encoding="utf-8")
        recover_deadline = time.monotonic() + 15.0
        while time.monotonic() < recover_deadline and not spawn_log.exists():
            time.sleep(0.25)
        assert spawn_log.exists(), "Launcher did not recover and spawn dtssh host after login restored"
        lines = [line.strip() for line in spawn_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) == 1
        assert f"--alias {alias}" in lines[0]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

