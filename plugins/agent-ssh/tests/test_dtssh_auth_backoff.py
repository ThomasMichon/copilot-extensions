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
    assert "function Get-ChildLogPaths" in launcher_text
    assert "function Write-LauncherStatus" in launcher_text
    assert "function Test-DevTunnelAuthError" in launcher_text
    assert "function Get-DevTunnelAuthState" in launcher_text
    assert "function Read-BoundedTail" in launcher_text
    assert "function New-LauncherMonitorState" in launcher_text
    assert "function Invoke-LauncherChildExitTransition" in launcher_text
    assert "function Invoke-LauncherAuthWaitStep" in launcher_text
    assert "function Invoke-LauncherHealthTransition" in launcher_text
    assert "$script:OwnedChildLaunched = $true" in launcher_text
    assert "$script:OwnedChildLogsConsumed = $false" in launcher_text
    assert "SESSION REAP deferred: Dev Tunnels sign-in required" in launcher_text
    assert "PRESSURE REAP deferred: Dev Tunnels sign-in required" in launcher_text
    assert "unhealthy restart deferred: Dev Tunnels sign-in required" in launcher_text
    assert "Dev Tunnels relay authentication recovered" in launcher_text

    assert "function Get-LauncherStatusPath" in installer_text
    assert "function Read-LiveLauncherStatus" in installer_text
    assert "function Get-DevTunnelAuthState" in installer_text
    assert "if (-not $NoStart -and -not $script:LauncherWaitingForAuth) { Wait-DtsshHostIdentity }" in installer_text
    assert "if (-not $script:LauncherWaitingForAuth) { Wait-DtsshHostIdentity }" in installer_text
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
            $pPlain = Get-LauncherStatusPath -Directory $InstallDir -AliasName 'box' -ListenPort $Port
            $pTrailing = Get-LauncherStatusPath -Directory $InstallDir -AliasName 'box_' -ListenPort $Port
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
                distinct_paths       = ($p1 -ne $p2)
                trailing_underscore  = ($pPlain -ne $pTrailing)
                live_ok              = $live.IsLive
                live_state           = $live.Status.state
                live_auth            = $live.Status.auth_required
                live_remedy          = $live.Status.remediation
                live_reason          = $live.Status.reason
                reused_live          = $reused.IsLive
            }} | ConvertTo-Json -Compress
            """
        )
    )
    proc = _run_pwsh(script)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["distinct_paths"] is True
    assert data["trailing_underscore"] is True
    assert data["live_ok"] is True
    assert data["live_state"] == "auth_required"
    assert data["live_auth"] is True
    assert data["live_remedy"] == "dtssh login"
    assert data["live_reason"] == "Entra ID login required. line2"
    assert data["reused_live"] is False


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_production_monitor_transitions_cover_latched_backoff_adopted_host_and_recovery(
    tmp_path: Path,
) -> None:
    """Exercise the real extracted production transition functions without touching live Windows processes."""
    funcs = _extract_functions(
        LAUNCHER,
        [
            "Format-SingleLineDiagnostic",
            "Test-DevTunnelAuthError",
            "Read-BoundedTail",
            "Get-ChildLogPaths",
            "Clear-StaleChildLogs",
            "New-LauncherMonitorState",
            "Invoke-LauncherChildExitTransition",
            "Invoke-LauncherAuthWaitStep",
            "Invoke-LauncherHealthTransition",
        ],
    )
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + funcs
        + "\n"
        + dedent(
            f"""
            $dir = '{tmp_path}'
            $script:fakeAuthState = 'authenticated'
            function Get-DevTunnelAuthState {{
                param([Parameter(Mandatory)][string]$DtsshPath)
                return [pscustomobject]@{{ State = $script:fakeAuthState; Detail = $script:fakeAuthState }}
            }}

            # 1) Per-launch log isolation across concurrent aliases.
            $logsA = Get-ChildLogPaths -Directory $dir -AliasName 'alias-a' -ListenPort 2222 -LauncherPid 101 -Sequence 1
            $logsB = Get-ChildLogPaths -Directory $dir -AliasName 'alias-b' -ListenPort 2223 -LauncherPid 202 -Sequence 1
            [IO.File]::WriteAllText($logsA.ErrPath, 'transient exit')
            [IO.File]::WriteAllText($logsB.ErrPath, "devtunnel create: Unauthorized tunnel creation access: Anonymous does not have 'create' access scope")

            $now = [datetime]::new(2026, 12, 29, 12, 0, 0, [DateTimeKind]::Utc)
            $stateA = New-LauncherMonitorState -StartupAuth ([pscustomobject]@{{ State = 'authenticated'; Detail = 'Logged in' }}) -Now $now
            $stateA.OwnedChildLaunched = $true
            $stateA.OwnedChildLogsConsumed = $false
            $stateA.OwnedChildOutPath = $logsA.OutPath
            $stateA.OwnedChildErrPath = $logsA.ErrPath
            $exitA = Invoke-LauncherChildExitTransition -State $stateA -ExitCode 1 -DtsshPath 'dtssh.exe' -Now $now

            # 2) Alias B hits auth error while cached `user show` still reports `authenticated` -> latched exponential backoff.
            $stateB = New-LauncherMonitorState -StartupAuth ([pscustomobject]@{{ State = 'authenticated'; Detail = 'Logged in' }}) -Now $now
            $backoffs = @()
            for ($i = 1; $i -le 4; $i++) {{
                $stateB.OwnedChildLaunched = $true
                $stateB.OwnedChildLogsConsumed = $false
                $stateB.OwnedChildOutPath = $logsB.OutPath
                $stateB.OwnedChildErrPath = $logsB.ErrPath
                $t = Invoke-LauncherChildExitTransition -State $stateB -ExitCode 1 -DtsshPath 'dtssh.exe' -Now $now
                $backoffs += $t.BackoffSec
                # Before deadline -> sleep; at deadline -> probe_start WITHOUT clearing latch.
                $beforeStep = Invoke-LauncherAuthWaitStep -State $stateB -DtsshPath 'dtssh.exe' -PollCapSec 5 -Now ($now.AddSeconds(1))
                $atDeadline = Invoke-LauncherAuthWaitStep -State $stateB -DtsshPath 'dtssh.exe' -PollCapSec 5 -Now $stateB.AuthNextRetryAt
                if ($beforeStep.Action -cne 'sleep' -or $atDeadline.Action -cne 'probe_start') {{
                    throw "Unexpected wait step: $($beforeStep.Action) / $($atDeadline.Action)"
                }}
            }}

            # 3) A subsequent non-auth exit on a latched probe while `user show` still says cached `authenticated` MUST keep latch!
            $logsB2 = Get-ChildLogPaths -Directory $dir -AliasName 'alias-b' -ListenPort 2223 -LauncherPid 202 -Sequence 2
            [IO.File]::WriteAllText($logsB2.ErrPath, 'transient network drop')
            $stateB.OwnedChildLaunched = $true
            $stateB.OwnedChildLogsConsumed = $false
            $stateB.OwnedChildOutPath = $logsB2.OutPath
            $stateB.OwnedChildErrPath = $logsB2.ErrPath
            $nonAuthOnLatch = Invoke-LauncherChildExitTransition -State $stateB -ExitCode 1 -DtsshPath 'dtssh.exe' -Now $now
            $nonAuthKeptLatch = ($nonAuthOnLatch.Kind -ceq 'auth_required' -and $stateB.AuthLatchedRejection -and $stateB.AuthBlocked)

            # 4) Startup auth_required applies to an ADOPTED live host too (blocks premature reap), and adopted exit ignores stale logs.
            $adoptedState = New-LauncherMonitorState -StartupAuth ([pscustomobject]@{{ State = 'auth_required'; Detail = 'Not logged in' }}) -AdoptedHostPid 999 -Now $now
            $adoptedBlockedAtStart = $adoptedState.AuthBlocked
            # Forced local banner check (RelayChecked=$false) must preserve auth_required, NOT mark healthy!
            $forcedLocal = Invoke-LauncherHealthTransition -State $adoptedState -RelayConnections -1 -RelayChecked $false -HasTunnelId $true -ScheduledHealthCheck $false -SshdOk $true -ConsecutiveFailureLimit 2 -DtsshPath 'dtssh.exe'
            # Relay show returns 0 conns (auth succeeded!) -> clears auth block and increments FailCount.
            $zeroConns = Invoke-LauncherHealthTransition -State $adoptedState -RelayConnections 0 -RelayChecked $true -HasTunnelId $true -ScheduledHealthCheck $true -SshdOk $true -ConsecutiveFailureLimit 2 -DtsshPath 'dtssh.exe'
            # Adopted child exit with stale auth err path must NOT attribute stale logs when OwnedChildLaunched=$false.
            $adoptedState.OwnedChildLaunched = $false
            $adoptedState.OwnedChildErrPath = $logsB.ErrPath
            $adoptedExit = Invoke-LauncherChildExitTransition -State $adoptedState -ExitCode 1 -DtsshPath 'dtssh.exe' -Now $now

            # 5) Unlatched startup auth_required backs off while Not logged in, then recovers automatically when Logged in.
            $script:fakeAuthState = 'auth_required'
            $unlatched = New-LauncherMonitorState -StartupAuth ([pscustomobject]@{{ State = 'auth_required'; Detail = 'Not logged in' }}) -InitialBackoffSec 60 -MaxBackoffSec 300 -Now $now
            $waitStillOut = Invoke-LauncherAuthWaitStep -State $unlatched -DtsshPath 'dtssh.exe' -PollCapSec 5 -Now $unlatched.AuthNextRetryAt
            $backoffAfterOut = $unlatched.AuthBackoffSec
            $script:fakeAuthState = 'authenticated'
            $waitRecovered = Invoke-LauncherAuthWaitStep -State $unlatched -DtsshPath 'dtssh.exe' -PollCapSec 5 -Now $unlatched.AuthNextRetryAt

            # 6) Without a tunnel ID, local SSH banner + cached `Logged in` must NOT clear a latched rejection!
            $noTunnelWhileLatched = Invoke-LauncherHealthTransition -State $stateB -RelayConnections -1 -RelayChecked $false -HasTunnelId $false -ScheduledHealthCheck $true -SshdOk $true -ConsecutiveFailureLimit 2 -DtsshPath 'dtssh.exe'
            $latchHeldWithoutTunnel = ($noTunnelWhileLatched.Outcome -ceq 'auth_required_preserved' -and $stateB.AuthBlocked -and $stateB.AuthLatchedRejection)

            # 7) Health check clears latched rejection on positive relay connections + sshd banner.
            $healthRecovered = Invoke-LauncherHealthTransition -State $stateB -RelayConnections 1 -RelayChecked $true -HasTunnelId $true -ScheduledHealthCheck $true -SshdOk $true -ConsecutiveFailureLimit 2 -DtsshPath 'dtssh.exe'

            # 8) Clear-StaleChildLogs prunes dead predecessor watchdog logs for this alias/port while keeping active logs and other aliases.
            $deadLogs = Get-ChildLogPaths -Directory $dir -AliasName 'alias-a' -ListenPort 2222 -LauncherPid 999999 -Sequence 1
            $curLogs  = Get-ChildLogPaths -Directory $dir -AliasName 'alias-a' -ListenPort 2222 -LauncherPid $PID -Sequence 2
            [IO.File]::WriteAllText($deadLogs.ErrPath, 'stale predecessor err')
            [IO.File]::WriteAllText($deadLogs.OutPath, 'stale predecessor out')
            [IO.File]::WriteAllText($curLogs.ErrPath, 'current err')
            [IO.File]::WriteAllText($curLogs.OutPath, 'current out')
            Clear-StaleChildLogs -Directory $dir -AliasName 'alias-a' -ListenPort 2222 -KeepPaths @($curLogs.OutPath, $curLogs.ErrPath)
            $prunedOk = (
                -not (Test-Path -LiteralPath $deadLogs.ErrPath) -and
                -not (Test-Path -LiteralPath $deadLogs.OutPath) -and
                (Test-Path -LiteralPath $curLogs.ErrPath) -and
                (Test-Path -LiteralPath $logsB.ErrPath)
            )

            [pscustomobject]@{{
                distinct_logs            = ($logsA.ErrPath -ne $logsB.ErrPath)
                alias_a_exit             = $exitA.Kind
                latched_backoffs         = $backoffs
                non_auth_keeps_latch     = $nonAuthKeptLatch
                adopted_blocked_start    = $adoptedBlockedAtStart
                forced_local_outcome     = $forcedLocal.Outcome
                zero_conns_cleared       = (-not $adoptedState.AuthBlocked -and $adoptedState.FailCount -eq 1 -and $zeroConns.Outcome -ceq 'unhealthy')
                adopted_exit_kind        = $adoptedExit.Kind
                unlatched_wait_out       = $waitStillOut.Action
                unlatched_backoff_out    = $backoffAfterOut
                unlatched_recovered      = ($waitRecovered.Action -ceq 'recovered_start' -and -not $unlatched.AuthBlocked)
                latch_held_no_tunnel     = $latchHeldWithoutTunnel
                health_cleared_latch     = ($healthRecovered.Outcome -ceq 'healthy' -and -not $stateB.AuthBlocked -and -not $stateB.AuthLatchedRejection -and $stateB.AuthBackoffSec -eq 60)
                stale_logs_pruned        = $prunedOk
            }} | ConvertTo-Json -Compress
            """
        )
    )
    proc = _run_pwsh(script)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["distinct_logs"] is True
    assert data["alias_a_exit"] == "restart"
    assert data["latched_backoffs"] == [60, 120, 240, 300]
    assert data["non_auth_keeps_latch"] is True
    assert data["adopted_blocked_start"] is True
    assert data["forced_local_outcome"] == "auth_required_preserved"
    assert data["zero_conns_cleared"] is True
    assert data["adopted_exit_kind"] == "restart"
    assert data["unlatched_wait_out"] == "backoff"
    assert data["unlatched_backoff_out"] == 120
    assert data["unlatched_recovered"] is True
    assert data["latch_held_no_tunnel"] is True
    assert data["health_cleared_latch"] is True
    assert data["stale_logs_pruned"] is True


@pytest.mark.skipif(PWSH is None or os.name != "nt", reason="Windows PowerShell 7 required")
@pytest.mark.guard
def test_install_host_status_reports_dtssh_login_and_honors_live_launcher_auth_rejection(
    tmp_path: Path,
) -> None:
    """Run real `install-host.ps1 status` with isolated LOCALAPPDATA and fake devtunnel/dtssh,
    including verifying that a live launcher's latched auth_required overrides cached `Logged in`."""
    local_app = tmp_path / "localappdata"
    install_dir = local_app / "agent-ssh-dtssh"
    dtssh_bin = local_app / "dtssh" / "bin"
    install_dir.mkdir(parents=True)
    dtssh_bin.mkdir(parents=True)

    (dtssh_bin / "dtssh.cmd").write_text("@echo off\necho dtssh 0.1.0-test\nexit /b 0\n", encoding="utf-8")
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

    # Healthy logged-in state with explicit tunnel.
    env["FAKE_STATE"] = "logged_in"
    proc_ok = _run_pwsh(
        f"& '{INSTALLER}' -Action status -Alias 'test-box' -Port 29991 -Tunnel 'explicit-tid.usw2' 3>&1",
        env=env,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr + proc_ok.stdout
    combined_ok = proc_ok.stdout + "\n" + proc_ok.stderr
    assert "devtunnel auth: logged in" in combined_ok
    assert "explicit-tid.usw2: 1 host connection(s)" in combined_ok

    # Cached `user show: Logged in` + NO tunnel record, but live launcher latched auth_required=true!
    # Run inside the same pwsh process so $PID + StartTime match the written launcher-status file.
    launcher_funcs = _extract_functions(
        LAUNCHER,
        [
            "Get-LauncherStatusPath",
            "Get-CurrentProcessStartTicks",
            "Format-SingleLineDiagnostic",
            "Write-LauncherStatus",
        ],
    )
    proc_latched = _run_pwsh(
        launcher_funcs
        + "\n"
        + dedent(
            f"""
            $Alias = 'test-box'
            $Port = 29991
            $script:LauncherStartTicks = Get-CurrentProcessStartTicks
            $stPath = Get-LauncherStatusPath -Directory '{install_dir}' -AliasName $Alias -ListenPort $Port
            Write-LauncherStatus -Path $stPath -State 'auth_required' -AuthRequired $true `
                -Reason "Unauthorized tunnel creation access" -Remediation 'dtssh login' `
                -BackoffSec 120 -NextRetryAt ([DateTime]::UtcNow.AddSeconds(120))
            & '{INSTALLER}' -Action status -Alias 'test-box' -Port 29991 3>&1
            """
        ),
        env=env,
    )
    assert proc_latched.returncode == 0, proc_latched.stderr + proc_latched.stdout
    combined_latched = proc_latched.stdout + "\n" + proc_latched.stderr
    assert "devtunnel sign-in required" in combined_latched
    assert "Unauthorized tunnel creation access" in combined_latched
    assert "dtssh login" in combined_latched
    assert "install-host.ps1 stop; start" not in combined_latched


