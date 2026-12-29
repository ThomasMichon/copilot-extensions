#Requires -Version 7.0
<#
.SYNOPSIS
    Self-healing launcher for `dtssh host` — exposes THIS machine's user-side
    interactive sessions (agent-worktrees / psmux / copilot) over SSH-via-DevTunnel
    so they can be joined and driven from other mesh boxes, and keeps that reach
    alive.

.DESCRIPTION
    Runs as the interactive user (started at logon by a per-user scheduled task,
    falling back to a Startup-folder shortcut where policy refuses the task, or
    manually via `install-host.ps1 start`), NOT as SYSTEM or a Windows service.
    This is deliberate on two counts:

      1. What we reach is user-side. The psmux sessions and the copilot agents
         inside them only exist within the user's interactive logon and need the
         user's own ADO/GitHub credentials. A headless/SYSTEM host would have
         nothing to attach and none of the user's auth — so binding the host to
         the interactive session is correct, not a limitation. The logon task
         runs with that interactive token, in that session.
      2. It needs no elevation: a task whose logon trigger and principal name
         the current user can be registered without admin rights (an any-user
         logon trigger cannot). It is preferred over the Startup folder because
         Explorer starts Run-key and Startup entries one at a time, so on a busy
         logon a shortcut can fire many minutes after sign-in.

    dtssh hosts a dedicated loopback sshd (default port 2222) that authenticates
    THIS interactive Entra user, so a remote `ssh <alias>` lands as the same user
    and can attach the running psmux server. `--persist` reuses a stable client
    identity + tunnel + host key across logons so the client-side alias and pinned
    host key stay valid.

    SELF-HEALING WATCHDOG. Bare `dtssh host --persist` does NOT always recover when
    the Azure relay silently drops the tunnel: the process keeps running and :2222
    keeps listening locally, but `devtunnel show` reports **0 host connections**, so
    remote clients can no longer reach the box. To fix that, this launcher runs
    `dtssh host` as a MONITORED child and, every -HealthCheckSec, queries the
    tunnel's relay host-connection count. If it reads 0 for -ConsecutiveFailures
    checks in a row (or the child exits), it restarts the child. Because of
    `--persist`, a restart REUSES the same tunnel id + host key (no rotation, no
    client re-`discover` needed).

    The relay count alone is NOT sufficient: the dtssh host can stay connected to
    the relay (host-conn > 0) while its dedicated sshd CHILD dies, leaving :$Port
    with no listener and remote reach silently broken until an interactive re-host
    (#576). So each cycle ALSO probes the sshd and restarts the child when it is
    not serving, even when the relay count looks healthy.

    The sshd probe reads the SSH IDENTIFICATION BANNER, not just a bare TCP
    connect. A bare connect is ALSO insufficient: a *wedged* sshd — one whose
    pre-auth slots are saturated because half-open/idle pre-auth connections
    piled up past `MaxStartups` (OpenSSH default 10:30:100) — keeps ACCEPTING the
    TCP connection but never sends its banner, so a connect-only probe reads
    healthy while remote reach is fully broken. Observed in the wild as a
    multi-day silent outage: 500+ Established pre-auth connections on :$Port,
    both the relay count and a bare-connect probe green, yet every `ssh <alias>`
    (even from the host itself) closed pre-banner. Reading the banner is the
    discriminator that lets the watchdog detect the wedge and restart — and the
    restart's Clear-DedicatedSshd reaps the piled-up connections. A soft
    early-warning also logs when the Established-connection count on :$Port
    crosses -PreAuthWarnThreshold, before saturation fully wedges the port.

    The tunnel id is the explicit -Tunnel argument when supplied; otherwise it is
    resolved from dtssh's own persisted record
    (`%LOCALAPPDATA%\dtssh\host\service-<alias>.tunnel`), falling back to matching
    the alias against `devtunnel list` descriptions. If no tunnel id can be
    resolved, the launcher degrades to process-only monitoring (restart on child
    exit) so it never becomes worse than the old one-shot behavior, and retries
    resolution on every scheduled health check until relay monitoring can start.

    HEADLESS. The `dtssh host` child is started with a detached, redirected,
    out-of-process `Start-Process -NoNewWindow` — NOT in-process (`& $dtssh`).
    Invoking a long-running console app in-process from a hidden pwsh re-shows the
    launcher's console, popping a visible dtssh/pwsh window at logon. `-NoNewWindow`
    sets CreateNoWindow (CREATE_NO_WINDOW) so no console window is ever allocated —
    which, unlike `-WindowStyle Hidden`, the DefTerm handoff cannot re-show as a
    window (windows-launch-hardening #786). Redirected stdio keeps the host fully
    headless while the real child handle stays pid-trackable by the watchdog.

    Idempotent / single-instance: a named mutex + a running-host check ensure a
    second launch at logon (or a manual start) never double-hosts.

.PARAMETER Alias
    Client-side alias to publish — the canonical machine name, i.e. the machine's
    `machines.yaml` registry key (default: the lowercased COMPUTERNAME). Machines
    whose COMPUTERNAME differs from their desired alias MUST pass `-Alias`
    explicitly.

.PARAMETER Port
    Loopback port for the dedicated sshd (default 2222).

.PARAMETER Tunnel
    Optional explicit Dev Tunnel id to host (passed through to `dtssh host
    --tunnel`). Normally omitted — `--persist` reuses the recorded tunnel.

.PARAMETER User
    Optional user override passed through to `dtssh host --user`.

.PARAMETER HealthCheckSec
    Seconds between relay health checks (default 120).

.PARAMETER PressureCheckSec
    Seconds between local sshd connection-pressure checks (default 5). This is
    intentionally much shorter than HealthCheckSec because released dtssh
    builds can leak one connection per completed command and OpenSSH begins
    probabilistic MaxStartups drops at 10 connections.

.PARAMETER SessionClassificationSec
    Minimum seconds between full sshd process-tree classifications (default
    15). The launcher refreshes sooner when the cached authenticated-root count
    puts the estimated pre-auth population near a warning or reap threshold.

.PARAMETER ConsecutiveFailures
    Number of consecutive unhealthy health checks before restarting the child
    (default 2). Unhealthy means either zero relay host connections or no SSH
    banner. With the default interval that heals a wedged tunnel in ~4 min.

.PARAMETER GracePeriodSec
    Seconds to wait after (re)starting `dtssh host` before the first health check
    (default 45) — lets the relay register the host before we judge it. Local
    connection-pressure checks continue during this grace period.

.PARAMETER PreAuthWarnThreshold
    Estimated unauthenticated-connection count on :$Port at which the launcher
    logs a soft pre-saturation warning (default 8 — below OpenSSH's default
    MaxStartups drop onset of 10). The estimate subtracts authenticated sshd
    session roots from the total Established count. Set to 0 to disable.

.PARAMETER PreAuthReapThreshold
    Estimated unauthenticated-connection count on :$Port at which the launcher
    PREEMPTIVELY restarts the host to reap the pile-up (default 9), before
    OpenSSH's default MaxStartups drop onset of 10. Reaping is deferred while a
    command-bearing or actively forwarding SSH session exists, or when session
    classification is unavailable. Set to 0 to disable.

.PARAMETER IdleSessionWarnThreshold
    Top-level dedicated-sshd session-tree count at which the launcher logs
    released-build relay leakage (default 4). Set to 0 to disable.

.PARAMETER IdleSessionReapThreshold
    Idle session-tree count at which the launcher recycles the host (default
    8), but only when no command-bearing session tree is active. Idle
    forwarding-only sessions may be included; active forwarded TCP
    channels are classified command-bearing and protected.

.PARAMETER NoMonitor
    Legacy one-shot mode: start `dtssh host` hidden and exit, with no health
    monitoring. Kept as a fallback.

.NOTES
    Requires: dtssh on PATH or at %LOCALAPPDATA%\dtssh\bin\dtssh.exe, and a
    logged-in devtunnel session (`dtssh login`).
#>
param(
    [string]$Alias = "$(($env:COMPUTERNAME).ToLowerInvariant())",
    [int]$Port                = 2222,
    [string]$Tunnel,
    [string]$User,
    [int]$HealthCheckSec      = 120,
    [int]$PressureCheckSec    = 5,
    [int]$SessionClassificationSec = 15,
    [int]$OrphanProxyGraceSec = 120,
    [int]$ConsecutiveFailures = 2,
    [int]$GracePeriodSec      = 45,
    [int]$PreAuthWarnThreshold = 8,
    [int]$PreAuthReapThreshold = 9,
    [int]$IdleSessionWarnThreshold = 4,
    [int]$IdleSessionReapThreshold = 8,
    [int]$AuthBackoffInitialSec = 60,
    [int]$AuthBackoffMaxSec   = 300,
    [switch]$NoMonitor
)

$ErrorActionPreference = 'Stop'

$instanceHelper = Join-Path $PSScriptRoot 'daemon_instances.ps1'
if (-not (Test-Path -LiteralPath $instanceHelper -PathType Leaf)) {
    $instanceHelper = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..\..\..\libs\agent-procutil\src\agent_procutil\daemon_instances.ps1'))
}
if (-not (Test-Path -LiteralPath $instanceHelper -PathType Leaf) -or
    ((Get-Item -LiteralPath $instanceHelper).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'The common daemon instance binding is unavailable.'
}
. $instanceHelper
$launcherInstance = Enter-DaemonInstance -Service 'agent-ssh-dtssh-watchdog' `
    -RuntimeRoot $PSScriptRoot -Source $PSCommandPath -Purpose production
$script:HostInstances = @{}

try {
# ── Paths, logging ───────────────────────────────────────────────────────

$dtExe = if (Get-Command dtssh -ErrorAction SilentlyContinue) {
    (Get-Command dtssh).Source
} else {
    Join-Path $env:LOCALAPPDATA 'dtssh\bin\dtssh.exe'
}

# Make sure dtssh + the no-admin OpenSSH sshd are resolvable even when launched
# from a bare Startup pwsh that didn't inherit the prepped PATH.
foreach ($d in @((Join-Path $env:LOCALAPPDATA 'dtssh\bin'), (Join-Path $env:LOCALAPPDATA 'OpenSSH-Win64'))) {
    if ((Test-Path $d) -and ($env:Path -notlike "*$d*")) { $env:Path = "$d;$env:Path" }
}

$logDir   = Join-Path $env:LOCALAPPDATA 'agent-ssh-dtssh'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log      = Join-Path $logDir 'dtssh-host.log'
$childOut = Join-Path $logDir 'dtssh-host.out.log'
$childErr = Join-Path $logDir 'dtssh-host.err.log'
$MaxLogSizeBytes = 5MB

function Write-Log {
    param([string]$m, [string]$Level = 'INFO')
    $line = "$(Get-Date -Format o)  [$Level] $m"
    try {
        if ((Test-Path $log) -and (Get-Item $log).Length -gt $MaxLogSizeBytes) {
            $archive = "$log.1"
            if (Test-Path $archive) { Remove-Item $archive -Force -ErrorAction SilentlyContinue }
            Rename-Item $log $archive -ErrorAction SilentlyContinue
        }
        Add-Content -LiteralPath $log -Value $line -ErrorAction SilentlyContinue
    } catch { }
}

function Get-LauncherStatusPath {
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][string]$AliasName,
        [Parameter(Mandatory)][int]$ListenPort
    )
    $safe = ($AliasName -replace '[^A-Za-z0-9._-]', '_')
    if (-not $safe) { $safe = 'default' }
    return Join-Path $Directory "launcher-status-$safe-$ListenPort.json"
}

function Get-CurrentProcessStartTicks {
    try {
        $proc = Get-Process -Id $PID -ErrorAction Stop
        return $proc.StartTime.ToUniversalTime().Ticks.ToString()
    } catch { return $null }
}

function Format-SingleLineDiagnostic {
    param([string]$Text, [int]$MaxLen = 240)
    if (-not $Text) { return '' }
    $clean = (($Text -replace '[\r\n]+', ' ') -replace '\s+', ' ').Trim()
    if ($clean.Length -gt $MaxLen) { return $clean.Substring(0, $MaxLen) }
    return $clean
}

function Write-LauncherStatus {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$State,
        [bool]$AuthRequired = $false,
        [string]$Reason = '',
        [string]$Remediation = '',
        [int]$BackoffSec = 0,
        [Nullable[datetime]]$NextRetryAt = $null,
        [Nullable[int]]$HostPid = $null
    )
    try {
        $payload = [ordered]@{
            version                 = 1
            alias                   = $Alias
            port                    = $Port
            launcher_pid            = $PID
            launcher_start_ticks    = $script:LauncherStartTicks
            state                   = $State
            auth_required           = $AuthRequired
            reason                  = if ($Reason) { Format-SingleLineDiagnostic $Reason } else { $null }
            remediation             = if ($Remediation) { $Remediation } else { $null }
            backoff_sec             = $BackoffSec
            next_retry_at           = if ($null -ne $NextRetryAt) { ([datetime]$NextRetryAt).ToUniversalTime().ToString('o') } else { $null }
            host_pid                = $HostPid
            updated_at              = [DateTime]::UtcNow.ToString('o')
        } | ConvertTo-Json -Depth 4
        $tmp = "$Path.$PID.tmp"
        $bak = "$Path.$PID.bak"
        [IO.File]::WriteAllText($tmp, $payload, [Text.UTF8Encoding]::new($false))
        try {
            if (Test-Path -LiteralPath $Path) {
                [IO.File]::Replace($tmp, $Path, $bak, $true)
            } else {
                try {
                    [IO.File]::Move($tmp, $Path)
                } catch [IO.IOException] {
                    if (-not (Test-Path -LiteralPath $Path)) { throw }
                    [IO.File]::Replace($tmp, $Path, $bak, $true)
                }
            }
        } finally {
            Remove-Item -LiteralPath $tmp, $bak -Force -ErrorAction SilentlyContinue
        }
    } catch { }
}

function Test-DevTunnelAuthError {
    param([string]$Text)
    if (-not $Text) { return $false }
    return ($Text -match '(?i)(Entra ID login required|Unauthorized tunnel creation access|Anonymous does not have ''(?:create|host)'' access scope|\bLogin required\b|\bNot logged in\b|devtunnel user login|authentication (?:has )?expired|sign-?in (?:is )?required)')
}

function Get-DevTunnelAuthState {
    # dtssh has no `login --status` subcommand; query the bundled devtunnel CLI.
    param([Parameter(Mandatory)][string]$DtsshPath)
    $devtunnel = Join-Path (Split-Path $DtsshPath -Parent) 'devtunnel.exe'
    if (-not (Test-Path $devtunnel)) {
        $cmd = Get-Command devtunnel -ErrorAction SilentlyContinue
        if (-not $cmd) { return [pscustomobject]@{ State = 'unknown'; Detail = 'devtunnel CLI not found' } }
        $devtunnel = $cmd.Source
    }
    $prevPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $raw = @(& $devtunnel user show --json 2>&1)
        $exitCode = $LASTEXITCODE
    } catch {
        return [pscustomobject]@{ State = 'unknown'; Detail = Format-SingleLineDiagnostic "$_" }
    } finally {
        $ErrorActionPreference = $prevPref
    }
    $text = ($raw | ForEach-Object { "$_" }) -join "`n"
    try {
        $parsed = $text | ConvertFrom-Json -ErrorAction Stop
        if ($parsed -and $parsed.PSObject.Properties['status']) {
            $st = "$($parsed.status)".Trim()
            if ($st -ceq 'Logged in') {
                return [pscustomobject]@{ State = 'authenticated'; Detail = 'Logged in' }
            }
            if ($st -ceq 'Not logged in') {
                return [pscustomobject]@{ State = 'auth_required'; Detail = 'Not logged in' }
            }
        }
    } catch { }
    if ($exitCode -ne 0 -and (Test-DevTunnelAuthError -Text $text)) {
        return [pscustomobject]@{ State = 'auth_required'; Detail = Format-SingleLineDiagnostic $text }
    }
    return [pscustomobject]@{ State = 'unknown'; Detail = Format-SingleLineDiagnostic $text }
}

function Test-DevTunnelLogin {
    param([Parameter(Mandatory)][string]$DtsshPath)
    return ((Get-DevTunnelAuthState -DtsshPath $DtsshPath).State -eq 'authenticated')
}

function Read-BoundedTail {
    param([string]$Path, [int]$MaxBytes = 4096)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
    $fs = $null
    try {
        $fs = [IO.FileStream]::new(
            $Path,
            [IO.FileMode]::Open,
            [IO.FileAccess]::Read,
            [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
        )
        $len = $fs.Length
        if ($len -le 0) { return '' }
        $toRead = [int][Math]::Min($len, [long]$MaxBytes)
        $null = $fs.Seek($len - $toRead, [IO.SeekOrigin]::Begin)
        $buf = [byte[]]::new($toRead)
        $offset = 0
        while ($offset -lt $toRead) {
            $n = $fs.Read($buf, $offset, $toRead - $offset)
            if ($n -le 0) { break }
            $offset += $n
        }
        return [Text.Encoding]::UTF8.GetString($buf, 0, $offset)
    } catch {
        return ''
    } finally {
        if ($fs) { $fs.Dispose() }
    }
}

function Get-ChildLogPaths {
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][string]$AliasName,
        [Parameter(Mandatory)][int]$ListenPort,
        [Parameter(Mandatory)][int]$LauncherPid,
        [Parameter(Mandatory)][int]$Sequence
    )
    $safe = ($AliasName -replace '[^A-Za-z0-9._-]', '_')
    if (-not $safe) { $safe = 'default' }
    return [pscustomobject]@{
        OutPath = Join-Path $Directory "dtssh-host-$safe-$ListenPort-$LauncherPid-$Sequence.out.log"
        ErrPath = Join-Path $Directory "dtssh-host-$safe-$ListenPort-$LauncherPid-$Sequence.err.log"
    }
}

function Clear-StaleChildLogs {
    param(
        [Parameter(Mandatory)][string]$Directory,
        [Parameter(Mandatory)][string]$AliasName,
        [Parameter(Mandatory)][int]$ListenPort,
        [string[]]$KeepPaths = @()
    )
    if (-not (Test-Path -LiteralPath $Directory -PathType Container)) { return }
    $safe = ($AliasName -replace '[^A-Za-z0-9._-]', '_')
    if (-not $safe) { $safe = 'default' }
    $prefix = "dtssh-host-$safe-$ListenPort-"
    $keep = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($kp in $KeepPaths) {
        if ($kp) { $null = $keep.Add($kp) }
    }
    $pattern = "^$([regex]::Escape($prefix))(\d+)-\d+\.(?:out|err)\.log$"
    foreach ($entry in @(Get-ChildItem -LiteralPath $Directory -File -ErrorAction SilentlyContinue)) {
        if ($entry.Name -notmatch $pattern) { continue }
        if ($keep.Contains($entry.FullName)) { continue }
        $ownerPid = [int]$Matches[1]
        if ($ownerPid -ne $PID) {
            $ownerProc = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
            if ($ownerProc -and -not $ownerProc.HasExited -and $ownerProc.ProcessName -match '^pwsh') {
                continue
            }
        }
        Remove-Item -LiteralPath $entry.FullName -Force -ErrorAction SilentlyContinue
    }
}

$script:LauncherStatusPath = Get-LauncherStatusPath -Directory $logDir -AliasName $Alias -ListenPort $Port
$script:LauncherStartTicks = Get-CurrentProcessStartTicks
$script:LaunchSeq = 0
$script:OwnedChildOutPath = $null
$script:OwnedChildErrPath = $null

if (-not (Test-Path $dtExe)) { Write-Log "ERROR: dtssh not found at $dtExe" 'ERROR'; exit 1 }

# ── Scrub inherited terminal-multiplexer session vars (nesting guard) ─────
# If this launcher was started from inside a psmux/tmux pane (e.g. a manual
# `install-host.ps1 start` from the operator's own terminal), it inherits
# TMUX / TMUX_PANE / PSMUX_SESSION[_NAME] pointing at that pane's session.
# Those propagate down to the `dtssh host` child, its dedicated sshd, and thus
# EVERY incoming SSH session -- which then believes it is nested inside a psmux
# session, so `psmux new` / create-attach refuses ("sessions should be nested
# with care, unset PSMUX_SESSION to force"). Clear them so hosted SSH sessions
# start with a clean, un-nested multiplexer environment.
$scrubbed = @()
foreach ($v in @('TMUX', 'TMUX_PANE', 'PSMUX_SESSION', 'PSMUX_SESSION_NAME')) {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue; $scrubbed += $v }
}
if ($scrubbed.Count) { Write-Log "scrubbed inherited multiplexer session vars for hosted SSH sessions: $($scrubbed -join ', ')" }

# ── Tunnel-id resolution (for relay health checks) ───────────────────────

function Resolve-TunnelId {
    <#
      An explicit -Tunnel is the tunnel the child hosts, so monitor it. Otherwise
      dtssh persists the tunnel id per alias at
      %LOCALAPPDATA%\dtssh\host\service-<alias>.tunnel. Prefer that; fall back to
      matching the alias against `devtunnel list` descriptions. Returns $null if
      it cannot be determined (→ process-only monitoring).
    #>
    param([string]$AliasName)

    if ($Tunnel -and $Tunnel.Trim()) { return $Tunnel.Trim() }

    $rec = Join-Path $env:LOCALAPPDATA "dtssh\host\service-$AliasName.tunnel"
    if (Test-Path $rec) {
        $id = (Get-Content $rec -Raw -ErrorAction SilentlyContinue).Trim()
        if ($id) { return $id }
    }

    # Fallback: scan devtunnel list for a dtssh tunnel advertising this alias.
    try {
        $raw = & devtunnel list 2>&1
        if ($LASTEXITCODE -eq 0) {
            foreach ($line in ($raw -split "`r?`n")) {
                if ($line -match '^\s*(\S+\.usw2|\S+\.\w{3,4})\s' -and $line -match 'dtssh') {
                    $cand = $Matches[1]
                    $desc = & devtunnel show $cand 2>&1 | Out-String
                    if ($desc -match "`"a`"\s*:\s*`"$([regex]::Escape($AliasName))`"") { return $cand }
                }
            }
        }
    } catch { }
    return $null
}

function Get-HostConnections {
    <# -2 = auth required, -1 = check failed/unknown, 0+ = relay host-connection count #>
    param([string]$TunnelId)
    $prevPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $raw = @(& devtunnel show $TunnelId 2>&1)
        $exitCode = $LASTEXITCODE
    } catch {
        Write-Log "health check exception: $_" 'WARN'
        return -1
    } finally {
        $ErrorActionPreference = $prevPref
    }
    $text = ($raw | ForEach-Object { "$_" }) -join "`n"
    if ($exitCode -ne 0) {
        if (Test-DevTunnelAuthError -Text $text) {
            Write-Log "devtunnel show auth required (exit $exitCode): $(Format-SingleLineDiagnostic $text)" 'WARN'
            return -2
        }
        Write-Log "devtunnel show failed (exit $exitCode): $(Format-SingleLineDiagnostic $text)" 'WARN'
        return -1
    }
    if ($text -match 'Host connections\s*:\s*(\d+)') { return [int]$Matches[1] }
    Write-Log "could not parse host connections from devtunnel show" 'WARN'
    return -1
}

# ── dtssh host process management ────────────────────────────────────────

function Get-RunningHostProc {
    $aliasPattern = [regex]::Escape($Alias)
    $portPattern = [regex]::Escape("$Port")
    $hosts = @(Get-CimInstance Win32_Process -Filter "Name='dtssh.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match '\bhost\b' })
    $exact = @($hosts |
        Where-Object {
            $_.CommandLine -match "(?:^|\s)--alias(?:\s+|=)`"?$aliasPattern(?:`"|\s|$)" -and
            $_.CommandLine -match "(?:^|\s)--port(?:\s+|=)`"?$portPattern(?:`"|\s|$)"
        })
    if ($exact.Count -gt 0) { return $exact | Select-Object -First 1 }
    if ($hosts.Count -eq 1) { return $hosts[0] }
    return $null
}

function Stop-GuardedProcessTree {
    param([int]$RootPid)
    if ($RootPid -le 0) { return }

    $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $byId = @{}
    $children = @{}
    foreach ($proc in $processes) { $byId[[int]$proc.ProcessId] = $proc }
    foreach ($proc in $processes) {
        $parent = [int]$proc.ParentProcessId
        $parentProc = $byId[$parent]
        if ($parentProc -and $proc.CreationDate -lt $parentProc.CreationDate) {
            continue
        }
        if (-not $children.ContainsKey($parent)) { $children[$parent] = @() }
        $children[$parent] = @($children[$parent]) + $proc
    }

    $queue = [System.Collections.Generic.Queue[int]]::new()
    $queue.Enqueue($RootPid)
    $seen = [System.Collections.Generic.HashSet[int]]::new()
    $ordered = [System.Collections.Generic.List[int]]::new()
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        if (-not $seen.Add($current)) { continue }
        $ordered.Add($current)
        if ($children.ContainsKey($current)) {
            foreach ($child in $children[$current]) {
                $queue.Enqueue([int]$child.ProcessId)
            }
        }
    }

    for ($i = $ordered.Count - 1; $i -ge 0; $i--) {
        $targetPid = $ordered[$i]
        $expected = $byId[$targetPid]
        $current = Get-CimInstance Win32_Process -Filter "ProcessId=$targetPid" -ErrorAction SilentlyContinue
        if (-not $expected -or -not $current -or $current.CreationDate -ne $expected.CreationDate) {
            continue
        }
        Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
    }
}

function Clear-OrphanedDtsshProxies {
    try {
        $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
        $byId = @{}
        foreach ($proc in $processes) { $byId[[int]$proc.ProcessId] = $proc }

        $now = Get-Date
        foreach ($proxy in @($processes | Where-Object {
            $_.Name -eq 'dtssh.exe' -and $_.CommandLine -match '\bproxy\b'
        })) {
            $parent = $byId[[int]$proxy.ParentProcessId]
            if ($parent -and $parent.CreationDate -le $proxy.CreationDate) {
                continue
            }
            if (($now - $proxy.CreationDate).TotalSeconds -lt $OrphanProxyGraceSec) {
                continue
            }

            $current = Get-CimInstance Win32_Process `
                -Filter "ProcessId=$($proxy.ProcessId)" -ErrorAction SilentlyContinue
            if (
                -not $current -or
                $current.CreationDate -ne $proxy.CreationDate -or
                $current.ExecutablePath -ne $proxy.ExecutablePath -or
                $current.CommandLine -notmatch '\bproxy\b'
            ) {
                continue
            }

            Stop-GuardedProcessTree ([int]$proxy.ProcessId)
            Write-Log "reaped orphaned dtssh proxy process tree (root pid $($proxy.ProcessId))"
        }

        foreach ($helper in @($processes | Where-Object { $_.Name -eq 'devtunnel.exe' })) {
            $parent = $byId[[int]$helper.ParentProcessId]
            if ($parent -and $parent.CreationDate -le $helper.CreationDate) {
                continue
            }
            if (($now - $helper.CreationDate).TotalSeconds -lt $OrphanProxyGraceSec) {
                continue
            }

            $current = Get-CimInstance Win32_Process `
                -Filter "ProcessId=$($helper.ProcessId)" -ErrorAction SilentlyContinue
            $currentParent = if ($current) {
                Get-CimInstance Win32_Process `
                    -Filter "ProcessId=$($current.ParentProcessId)" -ErrorAction SilentlyContinue
            }
            if (
                -not $current -or
                $current.CreationDate -ne $helper.CreationDate -or
                $current.ExecutablePath -ne $helper.ExecutablePath -or
                ($currentParent -and $currentParent.CreationDate -le $current.CreationDate)
            ) {
                continue
            }

            Stop-Process -Id ([int]$helper.ProcessId) -Force -ErrorAction SilentlyContinue
            Write-Log "reaped orphaned devtunnel helper (pid $($helper.ProcessId))"
        }
    } catch {
        Write-Log "orphaned dtssh process reap failed: $_" 'WARN'
    }
}

function Clear-DedicatedSshd {
    # dtssh spawns a dedicated child sshd on :$Port that it does NOT reap when the
    # host process dies. An orphaned listener then blocks the next start (it can't
    # bind :$Port, so the new host exits). Reap any sshd still listening on the
    # dedicated loopback port. Scoped to :$Port + Name='sshd' so the SYSTEM sshd
    # (:22) is never touched.
    try {
        $listeners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        foreach ($spid in @($listeners.OwningProcess | Sort-Object -Unique | Where-Object { $_ })) {
            $sp = Get-Process -Id $spid -ErrorAction SilentlyContinue
            if ($sp -and $sp.Name -eq 'sshd') {
                Stop-GuardedProcessTree $spid
                Write-Log "reaped dedicated sshd process tree (root pid $spid) on :$Port"
            }
        }
    } catch { Write-Log "sshd reap failed: $_" 'WARN' }
}

function Test-SshdServing {
    <#
      True only if the dedicated sshd on 127.0.0.1:$ProbePort completes a TCP
      connect AND emits an SSH identification banner ("SSH-...") within the
      timeout.

      This is deliberately STRONGER than a bare TCP connect. Two failure modes it
      must catch:
        - #576: the sshd CHILD dies, so :$Port has no listener at all (connect
          fails outright).
        - the pre-auth WEDGE: sshd is alive and still ACCEPTS the TCP connection,
          but its pre-auth slots are saturated (half-open/idle pre-auth
          connections piled up past MaxStartups), so it never sends its banner.
          A connect-only probe reads healthy here while remote reach is fully
          broken. Reading the banner is the discriminator; a restart then reaps
          the piled-up connections via Clear-DedicatedSshd.

      An SSH server sends its identification string first, before the client
      writes anything, so a plain connect+read (no handshake) surfaces the banner.
      A read timeout / short read / non-"SSH-" prefix all count as NOT serving.
    #>
    param([int]$ProbePort, [int]$TimeoutMs = 4000)
    $client = $null
    try {
        $client = [System.Net.Sockets.TcpClient]::new()
        $iar = $client.BeginConnect('127.0.0.1', $ProbePort, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
        $client.EndConnect($iar)
        if (-not $client.Connected) { return $false }
        $stream = $client.GetStream()
        $stream.ReadTimeout = $TimeoutMs
        $buf = [byte[]]::new(64)
        # Accumulate until we have enough bytes to test the "SSH-" prefix: a single
        # Read() can return a partial banner if it arrives split across TCP
        # segments, and a premature StartsWith check would false-negative and
        # needlessly restart a healthy sshd. A read timeout on a wedged sshd throws
        # (caught below => not serving).
        $got = 0
        while ($got -lt 4) {
            $n = $stream.Read($buf, $got, $buf.Length - $got)
            if ($n -le 0) { break }   # peer closed before sending a banner
            $got += $n
        }
        if ($got -lt 4) { return $false }
        return [System.Text.Encoding]::ASCII.GetString($buf, 0, $got).StartsWith('SSH-')
    } catch {
        # Includes the IOException thrown when the banner read times out on a
        # wedged sshd (accepts TCP, sends nothing) — correctly => not serving.
        return $false
    } finally {
        if ($client) { $client.Dispose() }
    }
}

function Get-EstablishedConnCount {
    <#
      Count Established TCP connections to the dedicated loopback sshd port. A
      large, growing count of pre-auth connections precedes a MaxStartups wedge;
      used as an early-warning signal (advisory — see PreAuthWarnThreshold).
      Returns -1 if the count can't be read.
    #>
    param([int]$ProbePort)
    try {
        return @(Get-NetTCPConnection -LocalPort $ProbePort -State Established -ErrorAction SilentlyContinue).Count
    } catch { return -1 }
}

function Get-DedicatedSshdSessionPressure {
    <#
      Classify the dedicated sshd's top-level session trees. Win32 OpenSSH
      creates a top-level `sshd-session -R` process before authentication and
      adds an `sshd-session -z` child after authentication. Only roots with a
      `-z` descendant are authenticated and eligible for idle/active
      classification; pre-auth roots remain part of MaxStartups pressure.

      A completed short dtssh command can leave the relay socket and its two
      sshd-session processes alive after every client process has exited. Those
      leaked authenticated trees have no command descendants. Interactive
      shells, commands, and SFTP sessions retain a non-sshd descendant and are
      classified active.

      A forwarding-only `ssh -N` session also has no command descendant, so the
      idle count is deliberately not called "provably stale". A tree that owns
      an Established TCP connection other than its inbound :$ProbePort socket
      is classified active, protecting an in-flight forwarded stream. Reaping
      is gated on zero command-bearing/forwarding roots; idle persistent
      forwards reconnect after the host recycle.
    #>
    param([int]$ProbePort)

    try {
        $listener = Get-NetTCPConnection -LocalPort $ProbePort -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $listener) { return $null }

        $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
        $byId = @{}
        foreach ($proc in $processes) { $byId[[int]$proc.ProcessId] = $proc }

        $children = @{}
        foreach ($proc in $processes) {
            $parent = [int]$proc.ParentProcessId
            $parentProc = $byId[$parent]
            if ($parentProc -and $proc.CreationDate -lt $parentProc.CreationDate) {
                continue  # stale ParentProcessId after PID reuse
            }
            if (-not $children.ContainsKey($parent)) { $children[$parent] = @() }
            $children[$parent] = @($children[$parent]) + $proc
        }

        $forwardingPids = [System.Collections.Generic.HashSet[int]]::new()
        foreach ($connection in @(
            Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue
        )) {
            if ($connection.LocalPort -ne $ProbePort) {
                [void]$forwardingPids.Add([int]$connection.OwningProcess)
            }
        }

        $roots = @($children[[int]$listener.OwningProcess] |
            Where-Object { $_.Name -eq 'sshd-session.exe' })
        $idle = 0
        $active = 0
        $authenticated = 0
        $preAuth = 0
        foreach ($root in $roots) {
            $queue = [System.Collections.Generic.Queue[int]]::new()
            $queue.Enqueue([int]$root.ProcessId)
            $seen = [System.Collections.Generic.HashSet[int]]::new()
            $isAuthenticated = (
                $root.CommandLine -match '(?:^|\s)-z(?:\s|$)'
            )
            $hasCommandDescendant = $false
            while ($queue.Count -gt 0) {
                $current = $queue.Dequeue()
                if (-not $seen.Add($current)) { continue }
                if ($forwardingPids.Contains($current)) {
                    $hasCommandDescendant = $true
                }
                if (-not $children.ContainsKey($current)) { continue }
                foreach ($child in @($children[$current])) {
                    $queue.Enqueue([int]$child.ProcessId)
                    if (
                        $child.Name -eq 'sshd-session.exe' -and
                        $child.CommandLine -match '(?:^|\s)-z(?:\s|$)'
                    ) {
                        $isAuthenticated = $true
                    }
                    if ($child.Name -notin @('sshd-session.exe', 'conhost.exe')) {
                        $hasCommandDescendant = $true
                    }
                }
            }
            if (-not $isAuthenticated) {
                $preAuth++
                continue
            }
            $authenticated++
            if ($hasCommandDescendant) { $active++ } else { $idle++ }
        }

        return [pscustomobject]@{
            AuthenticatedRoots = $authenticated
            PreAuthRoots       = $preAuth
            IdleRoots          = $idle
            ActiveRoots        = $active
        }
    } catch {
        Write-Log "sshd session-tree classification failed: $_" 'WARN'
        return $null
    }
}

function Get-EstimatedPreAuthConnCount {
    <#
      MaxStartups applies only to unauthenticated connections, not every
      Established socket. Subtract only roots proven authenticated by a
      descendant `sshd-session -z`; top-level `-R` roots exist before auth and
      must remain in the pressure estimate.
    #>
    param([int]$EstablishedCount, $SessionPressure)

    if ($EstablishedCount -lt 0) { return -1 }
    if (-not $SessionPressure) { return $EstablishedCount }
    return [Math]::Max(
        0,
        $EstablishedCount - [int]$SessionPressure.AuthenticatedRoots
    )
}

function Start-HostProc {
    <# Start `dtssh host --persist` as a hidden monitored child; return the Process. #>
    Clear-DedicatedSshd   # free :$Port — a prior child may have orphaned its sshd
    $dtArgs = @('host', '--persist', '--alias', $Alias, '--port', "$Port")
    if ($Tunnel) { $dtArgs += @('--tunnel', $Tunnel) }
    if ($User)   { $dtArgs += @('--user', $User) }
    Write-Log "starting: dtssh $($dtArgs -join ' ')"
    # -NoNewWindow sets CreateNoWindow (CREATE_NO_WINDOW) so NO console is
    # allocated -- unlike -WindowStyle Hidden, which the DefTerm handoff ignores and
    # can flash (windows-launch-hardening #786). It keeps the REAL child handle (pid
    # tracking + kill in the watchdog) and the native stdio->file redirects.
    foreach ($key in @($script:HostInstances.Keys)) {
        $owned = $script:HostInstances[$key]
        if ($owned.Process.HasExited) {
            Exit-DaemonInstance -Receipt $owned.Receipt -Process $owned.Process
            $script:HostInstances.Remove($key)
        }
    }
    $childInstance = New-DaemonInstanceReservation -Service 'agent-ssh-dtssh-host' `
        -RuntimeRoot $PSScriptRoot -Source $PSCommandPath
    $prevOut = $script:OwnedChildOutPath
    $prevErr = $script:OwnedChildErrPath
    $script:LaunchSeq++
    $launchLogs = Get-ChildLogPaths -Directory $logDir -AliasName $Alias -ListenPort $Port `
        -LauncherPid $PID -Sequence $script:LaunchSeq
    $proc = Start-Process -FilePath $dtExe -ArgumentList $dtArgs -NoNewWindow -PassThru `
        -RedirectStandardOutput $launchLogs.OutPath -RedirectStandardError $launchLogs.ErrPath -ErrorAction Stop
    try {
        $null = Set-DaemonInstanceProcess $childInstance $proc -Admitted
    } catch {
        try { $proc.Kill(); $null = $proc.WaitForExit(5000) } catch { }
        throw
    }
    Clear-StaleChildLogs -Directory $logDir -AliasName $Alias -ListenPort $Port `
        -KeepPaths @($launchLogs.OutPath, $launchLogs.ErrPath)
    $script:HostInstances[$proc.Id] = @{ Receipt=$childInstance; Process=$proc }
    $script:OwnedChildLaunched = $true
    $script:OwnedChildLogsConsumed = $false
    $script:OwnedChildOutPath = $launchLogs.OutPath
    $script:OwnedChildErrPath = $launchLogs.ErrPath
    Write-Log "dtssh host started hidden (pid $($proc.Id))"
    return $proc
}

function Stop-HostProc {
    <#
      Stop a dtssh host process and the dedicated loopback sshd it spawned (so
      :$Port is freed for the restart). The sshd reap is port-scoped and never
      touches the separate Windows OpenSSH service sshd (:22).
    #>
    param([int]$HostPid)
    if ($HostPid) {
        try { Stop-Process -Id $HostPid -Force -ErrorAction SilentlyContinue; Write-Log "stopped dtssh host (pid $HostPid)" }
        catch { Write-Log "failed to stop dtssh host pid ${HostPid}: $_" 'WARN' }
    }
    Clear-DedicatedSshd
}

# ── Devtunnel login sanity (non-fatal) ───────────────────────────────────

$startupAuth = Get-DevTunnelAuthState -DtsshPath $dtExe
if ($startupAuth.State -eq 'auth_required') {
    Write-Log "WARNING: Dev Tunnels sign-in required ($($startupAuth.Detail)); run 'dtssh login'." 'WARN'
} elseif ($startupAuth.State -ne 'authenticated') {
    Write-Log "WARNING: no signed-in devtunnel session detected; run 'dtssh login'. Continuing anyway." 'WARN'
}

# ── Legacy one-shot mode (no monitoring) ─────────────────────────────────

if ($NoMonitor) {
    if (Get-RunningHostProc) { Write-Log "dtssh host already running; nothing to do (NoMonitor)"; exit 0 }
    Write-Log "NoMonitor: hidden 'dtssh host --persist --alias $Alias --port $Port'"
    $null = Start-HostProc
    exit 0
}

# ── Single-instance (named mutex) ────────────────────────────────────────

$mutexName = "Global\DtsshHostLauncher_$Alias" # marketplace-isolation: allow shared-instance-mutex
$mutex = $null
try {
    $created = $false
    $mutex = [System.Threading.Mutex]::new($true, $mutexName, [ref]$created)
    if (-not $created) {
        if (-not $mutex.WaitOne(0)) {
            Write-Log "another launcher instance already running (mutex $mutexName); exiting"
            exit 0
        }
        Write-Log "acquired orphaned mutex — previous launcher crashed" 'WARN'
    }
} catch [System.Threading.AbandonedMutexException] {
    Write-Log "acquired abandoned mutex — previous launcher crashed" 'WARN'
}

function New-LauncherMonitorState {
    param(
        [Parameter(Mandatory)]$StartupAuth,
        [Nullable[int]]$AdoptedHostPid = $null,
        [int]$InitialBackoffSec = 60,
        [int]$MaxBackoffSec = 300,
        [datetime]$Now = (Get-Date)
    )
    $init = [Math]::Max(1, $InitialBackoffSec)
    $max = [Math]::Max($init, $MaxBackoffSec)
    $blocked = ($StartupAuth.State -ceq 'auth_required')
    $reason = if ($blocked) { $StartupAuth.Detail } else { $null }
    $nextRetry = if ($blocked -and $null -eq $AdoptedHostPid) { $Now.AddSeconds($init) } else { [datetime]::MinValue }
    return [pscustomobject]@{
        AuthBackoffInit      = $init
        AuthBackoffMax       = $max
        AuthBlocked          = $blocked
        AuthLatchedRejection = $false
        AuthReason           = $reason
        AuthBackoffSec       = $init
        AuthNextRetryAt      = $nextRetry
        FailCount            = 0
        OwnedChildLaunched   = $false
        OwnedChildLogsConsumed = $false
        OwnedChildOutPath    = $null
        OwnedChildErrPath    = $null
    }
}

function Invoke-LauncherChildExitTransition {
    param(
        [Parameter(Mandatory)]$State,
        [Parameter(Mandatory)][int]$ExitCode,
        [Parameter(Mandatory)][string]$DtsshPath,
        [datetime]$Now = (Get-Date)
    )
    $childDiag = ''
    if ($State.OwnedChildLaunched -and -not $State.OwnedChildLogsConsumed) {
        $State.OwnedChildLogsConsumed = $true
        $errTail = Read-BoundedTail -Path $State.OwnedChildErrPath -MaxBytes 4096
        $outTail = Read-BoundedTail -Path $State.OwnedChildOutPath -MaxBytes 4096
        $childDiag = "$errTail`n$outTail"
    }
    $childAuthError = ($ExitCode -ne 0) -and (Test-DevTunnelAuthError -Text $childDiag)
    $liveAuth = if (-not $childAuthError) { Get-DevTunnelAuthState -DtsshPath $DtsshPath } else { $null }
    if ($childAuthError -or ($liveAuth -and $liveAuth.State -ceq 'auth_required')) {
        $wasBlocked = [bool]$State.AuthBlocked
        $State.AuthBlocked = $true
        if ($childAuthError) { $State.AuthLatchedRejection = $true }
        $reason = if ($childAuthError) {
            Format-SingleLineDiagnostic (($childDiag -split "`r?`n" | Where-Object { Test-DevTunnelAuthError -Text $_ } | Select-Object -Last 1))
        } else {
            $liveAuth.Detail
        }
        if (-not $reason) { $reason = 'Dev Tunnels sign-in required' }
        $State.AuthReason = $reason
        $State.AuthBackoffSec = if ($wasBlocked) {
            [Math]::Min($State.AuthBackoffMax, $State.AuthBackoffSec * 2)
        } else {
            $State.AuthBackoffInit
        }
        $State.AuthNextRetryAt = $Now.AddSeconds($State.AuthBackoffSec)
        return [pscustomobject]@{
            Kind       = 'auth_required'
            Reason     = $State.AuthReason
            BackoffSec = $State.AuthBackoffSec
            NextRetryAt = $State.AuthNextRetryAt
        }
    }
    if ($State.AuthBlocked) {
        if (-not $State.AuthLatchedRejection -and $liveAuth -and $liveAuth.State -ceq 'authenticated') {
            $State.AuthBlocked = $false
            $State.AuthReason = $null
            $State.AuthBackoffSec = $State.AuthBackoffInit
            $State.AuthNextRetryAt = [datetime]::MinValue
            return [pscustomobject]@{ Kind = 'restart'; Reason = $null; BackoffSec = 0; NextRetryAt = $null }
        }
        # Preserve latched host/relay rejection (or unknown unlatched state) across
        # non-auth exits until hosting/relay recovery is positively verified.
        $State.AuthBackoffSec = [Math]::Min($State.AuthBackoffMax, $State.AuthBackoffSec * 2)
        $State.AuthNextRetryAt = $Now.AddSeconds($State.AuthBackoffSec)
        return [pscustomobject]@{
            Kind        = 'auth_required'
            Reason      = if ($State.AuthReason) { $State.AuthReason } else { 'Dev Tunnels sign-in required' }
            BackoffSec  = $State.AuthBackoffSec
            NextRetryAt = $State.AuthNextRetryAt
        }
    }
    return [pscustomobject]@{ Kind = 'restart'; Reason = $null; BackoffSec = 0; NextRetryAt = $null }
}

function Invoke-LauncherAuthWaitStep {
    param(
        [Parameter(Mandatory)]$State,
        [Parameter(Mandatory)][string]$DtsshPath,
        [int]$PollCapSec = 5,
        [datetime]$Now = (Get-Date)
    )
    if (-not $State.AuthBlocked) {
        return [pscustomobject]@{ Action = 'start'; SleepSec = 0; Reason = $null }
    }
    if ($Now -lt $State.AuthNextRetryAt) {
        $remSec = [int][Math]::Ceiling(($State.AuthNextRetryAt - $Now).TotalSeconds)
        $sleepSec = [Math]::Max(1, [Math]::Min([Math]::Max(1, $PollCapSec), $remSec))
        return [pscustomobject]@{ Action = 'sleep'; SleepSec = $sleepSec; Reason = $State.AuthReason }
    }
    $probe = Get-DevTunnelAuthState -DtsshPath $DtsshPath
    if ($probe.State -ceq 'auth_required') {
        $State.AuthReason = $probe.Detail
        $State.AuthBackoffSec = [Math]::Min($State.AuthBackoffMax, $State.AuthBackoffSec * 2)
        $State.AuthNextRetryAt = $Now.AddSeconds($State.AuthBackoffSec)
        return [pscustomobject]@{ Action = 'backoff'; SleepSec = 0; Reason = $State.AuthReason }
    }
    if (-not $State.AuthLatchedRejection) {
        if ($probe.State -ceq 'authenticated') {
            $State.AuthBlocked = $false
            $State.AuthReason = $null
            $State.AuthBackoffSec = $State.AuthBackoffInit
            $State.AuthNextRetryAt = [datetime]::MinValue
            return [pscustomobject]@{ Action = 'recovered_start'; SleepSec = 0; Reason = $null }
        }
        $State.AuthBackoffSec = [Math]::Min($State.AuthBackoffMax, $State.AuthBackoffSec * 2)
        $State.AuthNextRetryAt = $Now.AddSeconds($State.AuthBackoffSec)
        $State.AuthReason = "auth check inconclusive: $($probe.Detail)"
        return [pscustomobject]@{ Action = 'backoff'; SleepSec = 0; Reason = $State.AuthReason }
    }
    # Latched host/relay rejection: allow one bounded probe launch without resetting
    # AuthBlocked, AuthLatchedRejection, or AuthBackoffSec until hosting proves healthy.
    return [pscustomobject]@{ Action = 'probe_start'; SleepSec = 0; Reason = $State.AuthReason }
}

function Invoke-LauncherHealthTransition {
    param(
        [Parameter(Mandatory)]$State,
        [Parameter(Mandatory)][int]$RelayConnections,
        [Parameter(Mandatory)][bool]$RelayChecked,
        [Parameter(Mandatory)][bool]$HasTunnelId,
        [Parameter(Mandatory)][bool]$ScheduledHealthCheck,
        [Parameter(Mandatory)][bool]$SshdOk,
        [Parameter(Mandatory)][int]$ConsecutiveFailureLimit,
        [Parameter(Mandatory)][string]$DtsshPath
    )
    $relayAuthFailed = ($RelayChecked -and $RelayConnections -eq -2)
    if ($relayAuthFailed) {
        $State.AuthBlocked = $true
        $State.AuthLatchedRejection = $true
        $State.AuthReason = 'devtunnel show reported Dev Tunnels sign-in required'
        return [pscustomobject]@{ Outcome = 'auth_required'; RelayOk = $false; RestartAllowed = $false }
    }
    $relayVerified = ($RelayChecked -and $RelayConnections -ge 0)
    $relayOk = if ($RelayChecked -and $RelayConnections -eq 0) { $false } else { $true }
    if ($State.AuthBlocked -and $relayVerified) {
        $State.AuthBlocked = $false
        $State.AuthLatchedRejection = $false
        $State.AuthReason = $null
        $State.AuthBackoffSec = $State.AuthBackoffInit
        $State.AuthNextRetryAt = [datetime]::MinValue
    } elseif ($State.AuthBlocked -and -not $State.AuthLatchedRejection -and -not $HasTunnelId -and $ScheduledHealthCheck -and $SshdOk) {
        if ((Get-DevTunnelAuthState -DtsshPath $DtsshPath).State -ceq 'authenticated') {
            $State.AuthBlocked = $false
            $State.AuthLatchedRejection = $false
            $State.AuthReason = $null
            $State.AuthBackoffSec = $State.AuthBackoffInit
            $State.AuthNextRetryAt = [datetime]::MinValue
        }
    }
    if ($relayOk -and $SshdOk) {
        $State.FailCount = 0
        $outcome = if ($State.AuthBlocked) { 'auth_required_preserved' } else { 'healthy' }
        return [pscustomobject]@{ Outcome = $outcome; RelayOk = $true; RestartAllowed = $false }
    }
    $State.FailCount++
    $restartAllowed = ($State.FailCount -ge $ConsecutiveFailureLimit) -and (-not $State.AuthBlocked)
    $outcome = if ($State.FailCount -ge $ConsecutiveFailureLimit -and $State.AuthBlocked) {
        'restart_deferred_auth'
    } elseif ($restartAllowed) {
        'restart'
    } else {
        'unhealthy'
    }
    return [pscustomobject]@{ Outcome = $outcome; RelayOk = $relayOk; RestartAllowed = $restartAllowed }
}

# ── Monitor loop ─────────────────────────────────────────────────────────

$tunnelId = Resolve-TunnelId $Alias
if ($tunnelId) { Write-Log "monitoring tunnel '$tunnelId' (alias $Alias): health every ${HealthCheckSec}s, pressure every ${PressureCheckSec}s, restart after $ConsecutiveFailures unhealthy checks" }
else { Write-Log "could not resolve tunnel id for alias '$Alias' — process-only monitoring (restart on child exit) until it resolves" 'WARN' }

# Adopt an already-running host (e.g. from a prior boot) instead of duplicating.
$script:OwnedChildLaunched = $false
$script:OwnedChildLogsConsumed = $false
$hostProc = $null
$existing = Get-RunningHostProc
if ($existing) {
    $hostProc = Get-Process -Id $existing.ProcessId -ErrorAction SilentlyContinue
    if ($hostProc) { Write-Log "adopted existing dtssh host (pid $($hostProc.Id))" }
}

$monitorState = New-LauncherMonitorState -StartupAuth $startupAuth `
    -AdoptedHostPid $(if ($hostProc) { $hostProc.Id } else { $null }) `
    -InitialBackoffSec $AuthBackoffInitialSec -MaxBackoffSec $AuthBackoffMaxSec

if ($monitorState.AuthBlocked) {
    if ($hostProc) {
        Write-Log "Dev Tunnels sign-in required ($($monitorState.AuthReason)); protecting adopted host (pid $($hostProc.Id)) from unauthenticated restart — run 'dtssh login'" 'WARN'
        Write-LauncherStatus -Path $script:LauncherStatusPath -State 'auth_required' `
            -AuthRequired $true -Reason $monitorState.AuthReason -Remediation 'dtssh login' `
            -BackoffSec $monitorState.AuthBackoffSec -HostPid $hostProc.Id
    } else {
        Write-Log "Dev Tunnels sign-in required ($($monitorState.AuthReason)); deferring dtssh host start for $($monitorState.AuthBackoffSec)s — run 'dtssh login'" 'WARN'
        Write-LauncherStatus -Path $script:LauncherStatusPath -State 'auth_required' `
            -AuthRequired $true -Reason $monitorState.AuthReason -Remediation 'dtssh login' `
            -BackoffSec $monitorState.AuthBackoffSec -NextRetryAt $monitorState.AuthNextRetryAt
    }
} elseif ($hostProc) {
    Write-LauncherStatus -Path $script:LauncherStatusPath -State 'starting' `
        -AuthRequired $false -HostPid $hostProc.Id
}

$nextHealthCheckAt = [datetime]::MinValue
$nextSessionClassificationAt = [datetime]::MinValue
$sessionPressureCache = $null
try {
    while ($true) {
        if ($null -eq $hostProc -or $hostProc.HasExited) {
            if ($hostProc -and $hostProc.HasExited) {
                $exitCode = $hostProc.ExitCode
                $monitorState.OwnedChildLaunched = $script:OwnedChildLaunched
                $monitorState.OwnedChildLogsConsumed = $script:OwnedChildLogsConsumed
                $monitorState.OwnedChildOutPath = $script:OwnedChildOutPath
                $monitorState.OwnedChildErrPath = $script:OwnedChildErrPath
                $exitTransition = Invoke-LauncherChildExitTransition -State $monitorState -ExitCode $exitCode -DtsshPath $dtExe
                $script:OwnedChildLogsConsumed = $monitorState.OwnedChildLogsConsumed
                if ($exitTransition.Kind -ceq 'auth_required') {
                    Write-Log "dtssh host exited (code $exitCode) due to Dev Tunnels auth failure ($($exitTransition.Reason)); backing off $($exitTransition.BackoffSec)s — run 'dtssh login'" 'WARN'
                    Write-LauncherStatus -Path $script:LauncherStatusPath -State 'auth_required' `
                        -AuthRequired $true -Reason $exitTransition.Reason -Remediation 'dtssh login' `
                        -BackoffSec $exitTransition.BackoffSec -NextRetryAt $exitTransition.NextRetryAt
                } else {
                    Write-Log "dtssh host exited (code $exitCode); restarting" 'WARN'
                }
                $hostProc = $null
            }

            if ($monitorState.AuthBlocked) {
                $waitStep = Invoke-LauncherAuthWaitStep -State $monitorState -DtsshPath $dtExe -PollCapSec $PressureCheckSec
                if ($waitStep.Action -ceq 'sleep') {
                    Start-Sleep -Seconds $waitStep.SleepSec
                    continue
                }
                if ($waitStep.Action -ceq 'backoff') {
                    Write-Log "Dev Tunnels sign-in still required ($($waitStep.Reason)); backing off $($monitorState.AuthBackoffSec)s — run 'dtssh login'" 'WARN'
                    Write-LauncherStatus -Path $script:LauncherStatusPath -State 'auth_required' `
                        -AuthRequired $true -Reason $waitStep.Reason -Remediation 'dtssh login' `
                        -BackoffSec $monitorState.AuthBackoffSec -NextRetryAt $monitorState.AuthNextRetryAt
                    continue
                }
                if ($waitStep.Action -ceq 'recovered_start') {
                    Write-Log "Dev Tunnels sign-in restored; resuming dtssh host"
                } elseif ($waitStep.Action -ceq 'probe_start') {
                    Write-Log "retrying dtssh host after $($monitorState.AuthBackoffSec)s auth backoff to verify tunnel hosting" 'WARN'
                }
            }

            $hostProc = Start-HostProc
            $monitorState.FailCount = 0
            $sessionPressureCache = $null
            $nextSessionClassificationAt = [datetime]::MinValue
            if (-not $tunnelId) { $tunnelId = Resolve-TunnelId $Alias; if ($tunnelId) { Write-Log "resolved tunnel id after start: $tunnelId" } }
            if (-not $monitorState.AuthBlocked) {
                Write-LauncherStatus -Path $script:LauncherStatusPath -State 'starting' `
                    -AuthRequired $false -HostPid $hostProc.Id
            }
            $nextHealthCheckAt = (Get-Date).AddSeconds([Math]::Max(1, $GracePeriodSec))
            Start-Sleep -Seconds ([Math]::Max(1, $PressureCheckSec))
            continue
        }

        # Check local pressure frequently without querying the remote relay on
        # every pass. Released dtssh builds can leak a connection per completed
        # command, so the slower relay-health cadence cannot protect MaxStartups.
        Clear-OrphanedDtsshProxies
        $estConns = Get-EstablishedConnCount $Port

        # Released dtssh builds can leak one host-side forwarded connection and
        # sshd-session tree per completed command. Recycle once that idle
        # population is abnormal, but never while a command-bearing session is
        # active. The upstream relay teardown / ClientAlive fixes remain the
        # root solution; this keeps released binaries bounded.
        $classificationRelevant = (
            ($IdleSessionWarnThreshold -gt 0 -and $estConns -ge $IdleSessionWarnThreshold) -or
            ($IdleSessionReapThreshold -gt 0 -and $estConns -ge $IdleSessionReapThreshold) -or
            ($PreAuthWarnThreshold -gt 0 -and $estConns -ge $PreAuthWarnThreshold) -or
            ($PreAuthReapThreshold -gt 0 -and $estConns -ge $PreAuthReapThreshold)
        )
        $cachedPreAuthConns = Get-EstimatedPreAuthConnCount $estConns $sessionPressureCache
        $cachedPreAuthNearBoundary = (
            $sessionPressureCache -and (
                ($PreAuthWarnThreshold -gt 0 -and $cachedPreAuthConns -ge $PreAuthWarnThreshold) -or
                ($PreAuthReapThreshold -gt 0 -and $cachedPreAuthConns -ge $PreAuthReapThreshold)
            )
        )
        $shouldClassifySessions = (
            $classificationRelevant -and (
                $nextSessionClassificationAt -eq [datetime]::MinValue -or
                (Get-Date) -ge $nextSessionClassificationAt -or
                $cachedPreAuthNearBoundary
            )
        )
        if ($shouldClassifySessions) {
            $sessionPressureCache = Get-DedicatedSshdSessionPressure $Port
            $nextSessionClassificationAt = (Get-Date).AddSeconds(
                [Math]::Max(1, $SessionClassificationSec)
            )
        }
        $sessionPressure = $sessionPressureCache
        $preAuthConns = Get-EstimatedPreAuthConnCount $estConns $sessionPressure
        $forceHealthCheck = (
            $estConns -lt 0 -or
            ($classificationRelevant -and -not $sessionPressure)
        )
        if ($PreAuthWarnThreshold -gt 0 -and $preAuthConns -ge $PreAuthWarnThreshold) {
            Write-Log "pre-auth pressure: ~$preAuthConns unauthenticated connection(s) on :$Port (>= $PreAuthWarnThreshold; $estConns total Established; MaxStartups wedge risk)" 'WARN'
        }
        if (
            $sessionPressure -and
            $IdleSessionWarnThreshold -gt 0 -and
            $sessionPressure.IdleRoots -ge $IdleSessionWarnThreshold
        ) {
            Write-Log "relay-session pressure: $($sessionPressure.IdleRoots) idle/no-command root(s), $($sessionPressure.ActiveRoots) command-bearing root(s)" 'WARN'
        }
        if (
            $sessionPressure -and
            $IdleSessionReapThreshold -gt 0 -and
            $sessionPressure.IdleRoots -ge $IdleSessionReapThreshold
        ) {
            if ($monitorState.AuthBlocked) {
                Write-Log "SESSION REAP deferred: Dev Tunnels sign-in required (run 'dtssh login')" 'WARN'
            } elseif ($sessionPressure.ActiveRoots -gt 0) {
                Write-Log "SESSION REAP deferred: $($sessionPressure.ActiveRoots) command-bearing/forwarding SSH session(s) active" 'WARN'
            } else {
                Write-Log "SESSION REAP: $($sessionPressure.IdleRoots) idle/no-command SSH root(s) (>= $IdleSessionReapThreshold) — restarting host to drain released-build relay leakage" 'WARN'
                Stop-HostProc $hostProc.Id
                Start-Sleep -Seconds 3
                $hostProc = $null
                $monitorState.FailCount = 0
                $sessionPressureCache = $null
                $nextSessionClassificationAt = [datetime]::MinValue
                continue
            }
        }

        # Reachability ceiling below OpenSSH's default MaxStartups drop onset.
        # Protect command-bearing and actively forwarding sessions; otherwise
        # recycle even when process-tree classification found no authenticated
        # idle roots, because leaked pre-auth sockets do not have such roots.
        if (
            $PreAuthReapThreshold -gt 0 -and
            $preAuthConns -ge $PreAuthReapThreshold
        ) {
            if ($monitorState.AuthBlocked) {
                Write-Log "PRESSURE REAP deferred: Dev Tunnels sign-in required (run 'dtssh login')" 'WARN'
            } elseif (-not $sessionPressure) {
                Write-Log "PRESSURE REAP deferred: sshd session classification unavailable; forcing banner health check" 'WARN'
            } elseif ($sessionPressure.ActiveRoots -gt 0) {
                Write-Log "PRESSURE REAP deferred: $($sessionPressure.ActiveRoots) command-bearing/forwarding SSH session(s) active" 'WARN'
            } else {
                Write-Log "PRESSURE REAP: ~$preAuthConns unauthenticated connection(s) on :$Port (>= $PreAuthReapThreshold; $estConns total Established) — restarting before MaxStartups begins dropping clients" 'WARN'
                Stop-HostProc $hostProc.Id
                Start-Sleep -Seconds 3
                $hostProc = $null
                $monitorState.FailCount = 0
                $sessionPressureCache = $null
                $nextSessionClassificationAt = [datetime]::MinValue
                continue
            }
        }

        $scheduledHealthCheck = (Get-Date) -ge $nextHealthCheckAt
        if ($forceHealthCheck -or $scheduledHealthCheck) {
            # Health = relay connected AND the dedicated sshd is actually
            # SERVING. The banner probe distinguishes a listening-but-wedged
            # sshd from a usable one. Forced pressure-path checks stay local;
            # only the scheduled health cadence queries the remote relay.
            $relayChecked = $false
            $conns = -1
            # A first-ever host start persists its tunnel record only after the
            # host registers, so startup resolution can miss it. Keep retrying on
            # the relay cadence; otherwise a dead relay is never detected.
            if ($scheduledHealthCheck -and -not $tunnelId) {
                $tunnelId = Resolve-TunnelId $Alias
                if ($tunnelId) { Write-Log "resolved tunnel id '$tunnelId' (alias $Alias); relay health monitoring enabled" }
            }
            if ($scheduledHealthCheck -and $tunnelId) {
                $relayChecked = $true
                $conns = Get-HostConnections $tunnelId
            }
            $sshdOk = Test-SshdServing $Port
            if ($scheduledHealthCheck) {
                $nextHealthCheckAt = (Get-Date).AddSeconds([Math]::Max(1, $HealthCheckSec))
            }

            $wasAuthBlocked = [bool]$monitorState.AuthBlocked
            $prevFailCount = $monitorState.FailCount
            $health = Invoke-LauncherHealthTransition -State $monitorState `
                -RelayConnections $conns -RelayChecked $relayChecked `
                -HasTunnelId ([bool]$tunnelId) -ScheduledHealthCheck $scheduledHealthCheck `
                -SshdOk $sshdOk -ConsecutiveFailureLimit $ConsecutiveFailures -DtsshPath $dtExe

            if ($health.Outcome -ceq 'auth_required') {
                Write-LauncherStatus -Path $script:LauncherStatusPath -State 'auth_required' `
                    -AuthRequired $true -Reason $monitorState.AuthReason -Remediation 'dtssh login' `
                    -BackoffSec $monitorState.AuthBackoffSec -HostPid $hostProc.Id
                Write-Log "relay health check requires Dev Tunnels sign-in; keeping running host intact without restart loop — run 'dtssh login'" 'WARN'
            } else {
                if ($wasAuthBlocked -and -not $monitorState.AuthBlocked) {
                    Write-Log "Dev Tunnels relay authentication recovered"
                }
                if ($health.Outcome -ceq 'healthy') {
                    if ($prevFailCount -ne 0) { Write-Log "recovered: healthy (relay connected, sshd :$Port serving banner)" }
                    Write-LauncherStatus -Path $script:LauncherStatusPath -State 'healthy' `
                        -AuthRequired $false -HostPid $hostProc.Id
                } elseif ($health.Outcome -ceq 'auth_required_preserved') {
                    # Keep latched auth_required intact across forced local or transient checks.
                } else {
                    $reasons = @()
                    if (-not $health.RelayOk) { $reasons += '0 relay host-connections' }
                    if (-not $sshdOk)  { $reasons += "sshd :$Port not serving (no SSH banner$(if ($PreAuthWarnThreshold -gt 0 -and $preAuthConns -ge $PreAuthWarnThreshold) { "; ~$preAuthConns unauthenticated connections — likely MaxStartups pressure" }))" }
                    Write-Log "UNHEALTHY: $($reasons -join '; ') (consecutive $($monitorState.FailCount)/$ConsecutiveFailures)" 'WARN'
                    if (-not $monitorState.AuthBlocked) {
                        Write-LauncherStatus -Path $script:LauncherStatusPath -State 'unhealthy' `
                            -AuthRequired $false -Reason ($reasons -join '; ') -HostPid $hostProc.Id
                    }
                    if ($health.Outcome -ceq 'restart_deferred_auth') {
                        Write-Log "unhealthy restart deferred: Dev Tunnels sign-in required (run 'dtssh login')" 'WARN'
                    } elseif ($health.RestartAllowed) {
                        Write-Log "restarting dtssh host after $($monitorState.FailCount) unhealthy checks" 'WARN'
                        Stop-HostProc $hostProc.Id
                        Start-Sleep -Seconds 3
                        $hostProc = $null
                        $monitorState.FailCount = 0
                        $sessionPressureCache = $null
                        $nextSessionClassificationAt = [datetime]::MinValue
                        continue
                    }
                }
            }
        }

        Start-Sleep -Seconds ([Math]::Max(1, $PressureCheckSec))
    }
} finally {
    if ($mutex) { try { $mutex.ReleaseMutex() } catch { }; $mutex.Dispose() }
}
} finally {
    foreach ($owned in $script:HostInstances.Values) {
        if ($owned.Process.HasExited) {
            Exit-DaemonInstance -Receipt $owned.Receipt -Process $owned.Process
        }
    }
    Exit-DaemonInstance -Receipt $launcherInstance
}
