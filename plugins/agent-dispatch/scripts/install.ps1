<#
.SYNOPSIS
    agent-dispatch installer / lifecycle manager. PS5+ compatible.

.DESCRIPTION
    Canonical installer for the agent-dispatch runtime -- the same lifecycle
    shape as the agent-bridge installer (install|update|status|start|stop|
    uninstall), so the agent-worktrees plugin reconciler (runtimeScope:
    machine-gated) and `test-chamber services agent-dispatch <action>` both
    drive it.

    Creates the runtime at ~/.agent-dispatch/ (venv + package) and a
    ~/.local/bin/agent-dispatch.cmd binstub. Windows scheduling is optional:
    installation.json defaults to preserving existing tasks without creating
    missing ones. Independently enabled services use their user-mode owners. The
    always-on Windows host owns the coordinator (Phase 2, issue #2818); it binds
    adaptively by WSL networking mode (mirrored -> 127.0.0.1; NAT -> the
    vEthernet(WSL) IP, resolved at startup, never 0.0.0.0/LAN). This reverses the
    #2777 model where WSL owned the coordinator and Windows was a client.

    On a coordinator host it also reconciles the embody SUPERVISOR, which runs
    `agent-dispatch supervise --all-repos` so dispatched, LABELED tasks are
    turned into host embody autopilots unattended -- the Windows peer of the
    Linux systemd supervisor unit (cross-platform-parity). It is label-gated
    for safety (a label-less supervisor would embody every queued task): the
    classic loop runs only when AGENT_DISPATCH_SUPERVISE_LABELS is set in
    supervisor.env; its generated launcher hard-refuses a label-less run.
    Explicit enabled scheduling retains the compatibility task lifecycle.

.PARAMETER Action
    install (default) | prepare | update | status | start | stop | uninstall | task-retire.
    prepare constructs and health-gates a candidate without adopting it.
    task-retire only removes explicitly absent, identity-validated registrations.

.PARAMETER InstallationConfig
    Optional installation-bound policy selector, resolved before staging.

.PARAMETER ScheduledTaskNames
    Exact coordinator/supervisor-family names for task-retire only.

.PARAMETER InstallDir
    Override the runtime install directory (default: ~/.agent-dispatch).

.PARAMETER NoService
    Install/update the client (venv + binstub) only; do NOT install/start the
    coordinator capability (a deliberately client-only host). Also skips the
    embody supervisor (it needs a local coordinator).

.PARAMETER NoSupervisor
    Install everything EXCEPT supervisor reconciliation (the
    coordinator still installs on an eligible host).

.PARAMETER Purge
    On uninstall: also delete config, DB, and the env file.

.PARAMETER Force
    On update: bypass the downgrade guard (deliberate rollback). Env:
    AGENT_DISPATCH_ALLOW_DOWNGRADE=1.

.PARAMETER RequireGracefulCutover
    On update: fail without restart or supervisor reconciliation unless a
    routed coordinator cuts over successfully. Runtime selection may already
    have changed when a cutover fails.

.PARAMETER PreserveSupervisors
    With update -RequireGracefulCutover: leave supervisor definitions, processes
    and retained runtimes unchanged. This does not disable resident self-update.

.PARAMETER RetainedRuntime
    With restore: a record captured by retained_runtime.py before the update.
    Reuses its completed immutable marketplace assembly with mandatory strict
    cutover; never invokes the historical installer or rebuilds its runtime.
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'prepare', 'update', 'status', 'start', 'stop', 'uninstall', 'stamp', 'provision', 'restore', 'task-retire')]
    [string]$Action = 'install',
    [string]$InstallDir,
    [string]$InstallationConfig,
    [string[]]$ScheduledTaskNames,
    [switch]$NoService,
    [switch]$NoSupervisor,
    [switch]$Interactive,
    [switch]$Purge,
    [switch]$Force,
    [switch]$RequireGracefulCutover,
    [switch]$PreserveSupervisors,
    [string]$RetainedRuntime,
    [string]$RetainedRuntimeSha256,

    # DEPRECATED / no-op (Thread B): the graceful zdd cutover
    # (Invoke-CoordinatorCutover) is already the DEFAULT on `update` whenever a
    # live, routed coordinator is running -- activation always cuts over
    # automatically, so this opt-in is not required. The switch is still
    # ACCEPTED (so a caller such as the launch-path reconciler, which appends
    # it whenever a plugin declares `"zeroDowntimeUpdate": true`, doesn't
    # break) but has no effect.
    [switch]$ZeroDowntime,

    # Preview mode for the 'uninstall' action: print what WOULD be removed
    # without touching the filesystem, scheduled task, autostart, or firewall.
    [switch]$DryRun,
    [string]$WheelProfile,
    [string]$WheelDirectory,
    [string]$WheelPython,
    [string]$WheelUv
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

if ($env:COPILOT_EXTENSIONS_HUMAN_UTF8 -eq '1') {
    if (-not [IO.File]::Exists((Join-Path $PSScriptRoot 'installer-human-output.ps1'))) {
        throw 'Required installer human-output initializer is unavailable.'
    }
    . (Join-Path $PSScriptRoot 'installer-human-output.ps1')
}

if ($WheelProfile -or $WheelDirectory -or $WheelPython -or $WheelUv) {
    if (-not $WheelProfile -or -not $WheelDirectory -or -not $WheelPython -or -not $WheelUv -or
        $Action -notin @('install', 'update', 'provision')) {
        throw 'Closed wheels require profile, directory, Python and UV for install, update or provision'
    }
}
$NativeWheelSelection = $null


# Resolve selectors before the driver or marketplace self-stage changes CWD.
if ($InstallationConfig) {
    $InstallationConfig = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallationConfig)
    $PSBoundParameters['InstallationConfig'] = $InstallationConfig
    $env:AGENT_DISPATCH_INSTALLATION_CONFIG = $InstallationConfig
} elseif ($env:AGENT_DISPATCH_INSTALLATION_CONFIG) {
    $env:AGENT_DISPATCH_INSTALLATION_CONFIG = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
        $env:AGENT_DISPATCH_INSTALLATION_CONFIG)
}
if ($InstallDir) {
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
    $PSBoundParameters['InstallDir'] = $InstallDir
}
. (Join-Path $PSScriptRoot '..\src\agent_dispatch\windows-scheduling.ps1')
if ($Action -eq 'task-retire') {
    foreach ($option in @('NoService', 'NoSupervisor', 'Interactive', 'Purge', 'Force',
        'RequireGracefulCutover', 'PreserveSupervisors', 'RetainedRuntime',
        'RetainedRuntimeSha256', 'ZeroDowntime', 'DryRun')) {
        if ($PSBoundParameters.ContainsKey($option)) { throw "$option is not valid with task-retire" }
    }
    if (-not $InstallDir -or -not $ScheduledTaskNames) {
        throw 'task-retire requires an explicit installation root and exact task names'
    }
    $policy = Read-DispatchInstallationPolicy -Root $InstallDir -Config $InstallationConfig
    $legacy = (Join-Path $env:USERPROFILE '.agent-dispatch')
    $suffix = ''
    if (-not $InstallDir.Equals($legacy, [StringComparison]::OrdinalIgnoreCase)) {
        $hash = [Security.Cryptography.SHA256]::Create()
        try {
            $suffix = '-' + ([BitConverter]::ToString($hash.ComputeHash(
                [Text.Encoding]::UTF8.GetBytes($InstallDir.ToLowerInvariant())
            ))).Replace('-', '').Substring(0, 12).ToLowerInvariant()
        } finally { $hash.Dispose() }
    }
    Remove-DispatchScheduledTaskOnly -Root $InstallDir -Coordinator "agent-dispatch$suffix" `
        -Supervisor "agent-dispatch-supervisor$suffix" -Names $ScheduledTaskNames -Policy $policy
    exit 0
}
if ($ScheduledTaskNames) { throw '-ScheduledTaskNames is only valid with task-retire' }
if ($env:AGENT_DISPATCH_INSTALLATION_CONFIG -and $env:OS -eq 'Windows_NT' -and
    $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1' -and
    $Action -in @('install', 'update', 'provision', 'uninstall', 'restore')) {
    $driverSource = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'installer_driver.py'))
    $contextDeclaration = [regex]::Match($driverSource, '(?ms)^CONTEXT_KEYS\s*=\s*\((.*?)^\)')
    if (-not $contextDeclaration.Success -or
        $contextDeclaration.Groups[1].Value -notmatch '["'']AGENT_DISPATCH_INSTALLATION_CONFIG["'']') {
        throw 'Installer driver cannot carry this configuration selector; use the installation-root installation.json until provider support is available'
    }
}

# === install-contract:v4 payload-copy -- keep byte-identical across plugins ===
function Copy-InstallerStageDirectory {
    param([string]$Source, [string]$Destination)
    # Retain provider semantics for links; ordinary payload files use native copying.
    if ([IO.File]::GetAttributes($Source) -band [IO.FileAttributes]::ReparsePoint) {
        Copy-Item -LiteralPath $Source -Destination $Destination -Recurse -Force
        return
    }
    [void][IO.Directory]::CreateDirectory($Destination)
    foreach ($file in [IO.Directory]::EnumerateFiles($Source)) {
        $target = [IO.Path]::Combine($Destination, [IO.Path]::GetFileName($file))
        if ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint) {
            Copy-Item -LiteralPath $file -Destination $target -Force
        } else {
            [IO.File]::Copy($file, $target, $true)
        }
    }
    foreach ($directory in [IO.Directory]::EnumerateDirectories($Source)) {
        Copy-InstallerStageDirectory $directory ([IO.Path]::Combine($Destination, [IO.Path]::GetFileName($directory)))
    }
}
# === end install-contract:v4 payload-copy ===

if ($RequireGracefulCutover -and ($Action -ne 'update' -or $NoService)) {
    throw '-RequireGracefulCutover requires update without -NoService'
}
if ($PreserveSupervisors -and ($Action -ne 'update' -or -not $RequireGracefulCutover -or
    $NoService -or $NoSupervisor)) {
    throw '-PreserveSupervisors requires update -RequireGracefulCutover without -NoService or -NoSupervisor'
}
if ($Action -eq 'restore') {
    if (-not $RetainedRuntime -or $NoService -or $NoSupervisor) {
        throw 'restore requires -RetainedRuntime and full coordinator/supervisor reconciliation'
    }
} elseif ($RetainedRuntime -or $RetainedRuntimeSha256) {
    throw '-RetainedRuntime is valid only with restore'
}

. (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')

if ($env:OS -eq 'Windows_NT' -and
    $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1' -and
    $Action -in @('install', 'update', 'provision', 'uninstall', 'restore') -and
    -not ($Action -eq 'uninstall' -and $DryRun)) {
    $driverPayload = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $driverRoot = if ($InstallDir) { [IO.Path]::GetFullPath($InstallDir) }
        else { Join-Path $env:USERPROFILE '.agent-dispatch' }
    $driverOptions = @()
    foreach ($name in @('NoService', 'NoSupervisor', 'Interactive', 'Purge', 'Force',
        'RequireGracefulCutover', 'PreserveSupervisors', 'ZeroDowntime', 'DryRun')) {
        if ($PSBoundParameters.ContainsKey($name) -and [bool]$PSBoundParameters[$name]) {
            $driverOptions += $name
        }
    }
    $driverEntry = Enter-NativeInstallerDriver -Payload $driverPayload -Root $driverRoot `
        -Plugin 'agent-dispatch' -Action $Action -Options $driverOptions `
        -WheelProfile $WheelProfile -WheelDirectory $WheelDirectory -WheelPython $WheelPython -WheelUv $WheelUv `
        -RetainedRuntime $RetainedRuntime -RetainedRuntimeSha256 $RetainedRuntimeSha256
    if (-not $driverEntry.Participant -or $driverEntry.ExitCode -ne 0) { exit $driverEntry.ExitCode }
    $driverPython = $driverEntry.Python
    $driverArguments = $driverEntry.Arguments
    $script:DispatchBootstrapPython = $driverPython
}

# Raise the shared self-stage watchdog's deadline for THIS plugin specifically,
# via the exact per-plugin override hook the byte-identical
# install-contract:v4 self-stage block already reads
# ($__wdEnvVar = "<PLUGIN>_INSTALL_DEADLINE_SEC") -- deliberately set OUTSIDE
# that block (never edit its literal "480" default: tools/check-install-
# contract.py enforces it byte-identical across every plugin's own copy).
# agent-dispatch specifically can legitimately chain THREE sequential spans in
# its own worst case, not just the lock-wait alone: its own build (30-120s)
# PLUS waiting up to ~450s on its own cross-version activation/cutover lock
# ($script:GlobalActivationLockTimeoutSeconds, set further below) for ANOTHER
# invocation's reconciliation to finish, PLUS -- once THIS invocation finally
# acquires that lock -- its OWN cutover/reconciliation work (a real
# Invoke-CoordinatorCutover call, whose own zdd.cutover defaults allow up to
# health_timeout(60s) + drain_timeout(300s) + 60s of its own internal
# cutover-lease wait, ~420s). A genuine ~990s worst case (120 + 450 + 420)
# the shared 480s default -- or an under-sized override -- would kill mid-
# cutover, terminating a perfectly healthy install. An operator's own
# explicit override (env var already set before this script runs) always
# wins -- only supply a default when none is present. Checks BOTH the
# plugin-specific AND the documented generic cross-plugin override
# (docs/install-contract.md's resolution order:
# <NAME>_INSTALL_DEADLINE_SEC -> COPILOT_PLUGIN_INSTALL_DEADLINE_SEC ->
# default): setting only the plugin-specific variable here would mask an
# operator-provided generic value -- including 0 to disable the watchdog
# entirely -- since the self-stage block always resolves the
# plugin-specific name first.
$script:InstallerWatchdogDefaultApplied = $false
if (-not $env:AGENT_DISPATCH_INSTALL_DEADLINE_SEC -and -not $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC) { $env:AGENT_DISPATCH_INSTALL_DEADLINE_SEC = '1050'; $script:InstallerWatchdogDefaultApplied = $true }

# === install-contract:test-persistent-environment -- keep byte-identical across installers ===
function Get-CopilotPersistentEnvironmentVariable {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][ValidateSet('User', 'Machine')][string]$Target
    )
    $testMode = $env:COPILOT_EXTENSIONS_TEST_CONTAINED -eq '1' -or [bool]$env:PYTEST_CURRENT_TEST
    $effectiveTarget = if ($testMode) { 'Process' } else { $Target }
    return [Environment]::GetEnvironmentVariable($Name, $effectiveTarget)
}

function Set-CopilotPersistentEnvironmentVariable {
    param(
        [Parameter(Mandatory)][string]$Name,
        [AllowNull()][string]$Value,
        [Parameter(Mandatory)][ValidateSet('User', 'Machine')][string]$Target
    )
    $testMode = $env:COPILOT_EXTENSIONS_TEST_CONTAINED -eq '1' -or [bool]$env:PYTEST_CURRENT_TEST
    $effectiveTarget = if ($testMode) { 'Process' } else { $Target }
    [Environment]::SetEnvironmentVariable($Name, $Value, $effectiveTarget)
}
# === end install-contract:test-persistent-environment ===

# === install-contract:v4 self-stage -- keep byte-identical across plugins ===
# dotfiles #935: a plugin installer reads its own payload (src/, libs/,
# pyproject.toml) to build the venv, so while it runs -- especially if it wedges
# or times out -- it holds the SINGLETON `installed-plugins/<mkt>/<plugin>`
# payload dir open (CWD/handles). A concurrent `copilot plugin update <plugin>`
# then fails on Windows with os error 32 ("used by another process"): the payload
# freezes at the old version and reconcile keeps reverting the runtime toward it
# (the version-drift saga). Fix: when running from the marketplace payload, copy
# the WHOLE payload into a UNIQUE per-invocation staging dir OUTSIDE the payload
# and re-exec from there, so the singleton is touched only for the fast copy. A
# stalled run then holds only its own throwaway stage dir, never blocking the
# next invocation or a `copilot plugin update`. COPILOT_PLUGIN_STAGED_FROM tells
# Get-SourceKind the payload was really the marketplace (see below). Env-guarded
# against re-exec loops; the stage-dir path (not under installed-plugins) is a
# second guard. Best-effort, non-blocking reap of old stage dirs.
if (-not $env:COPILOT_PLUGIN_INSTALL_STAGED -or
    (($PSScriptRoot -replace '\\', '/') -match '/\.copilot/installed-plugins/')) {
    try {
        $__selfStageScriptDir = $PSScriptRoot
        $__selfStagePayload = (Resolve-Path (Join-Path $__selfStageScriptDir '..')).Path
        if (($__selfStagePayload -replace '\\', '/') -match '/\.copilot/installed-plugins/') {
            $__selfStageName = (Get-Content (Join-Path $__selfStagePayload 'plugin.json') -Raw | ConvertFrom-Json).name
            if ($__selfStageName) {
                # CWD guard (#1366): the sessionStart hook launches this installer
                # with CWD = the SINGLETON payload dir, so our process CWD is an
                # open directory handle that blocks `copilot plugin update` (os
                # error 32) for our whole lifetime -- including the watchdog
                # WaitForExit below and, on a self-stage failure, an in-place run.
                # Self-stage relocates our FILE reads but NOT the CWD handle, so
                # re-root the process CWD OFF the payload BEFORE the copy (absolute
                # paths make this safe). Set the WIN32 cwd (the real dir handle),
                # not just the PS provider location.
                Set-Location -LiteralPath $env:USERPROFILE
                [System.IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
                $__selfStageRoot = Join-Path (Join-Path $env:USERPROFILE ".$__selfStageName") '.install-stage'
                $__selfStageDir = Join-Path $__selfStageRoot ((Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfff') + "-$PID")
                New-Item -ItemType Directory -Force -Path $__selfStageDir | Out-Null
                $__selfStagedPayload = Join-Path $__selfStageDir (Split-Path -Leaf $__selfStagePayload)
                Copy-InstallerStageDirectory $__selfStagePayload $__selfStagedPayload
                $__selfStagedEntry = Join-Path (Join-Path $__selfStagedPayload 'scripts') (Split-Path -Leaf $PSCommandPath)
                # Best-effort reap of prior stage dirs; NEVER touch a live one.
                # Only remove a sibling whose owner pid (the <ts>-<pid> suffix) is
                # DEAD -- so a concurrent or wedged installer's dir is left alone
                # (it uses its own unique dir), honoring "a stalled install must
                # never block another copy". Dead leftovers are cleaned up.
                Get-ChildItem $__selfStageRoot -Directory -Force -ErrorAction SilentlyContinue |
                    Where-Object { $_.FullName -ne $__selfStageDir } |
                    ForEach-Object {
                        $__selfStageOwnerPid = 0
                        if ($_.Name -match '-(\d+)$') { [void][int]::TryParse($Matches[1], [ref]$__selfStageOwnerPid) }
                        $__selfStageOwnerAlive = $false
                        if ($__selfStageOwnerPid -gt 0) {
                            $__selfStageOwnerAlive = [bool](Get-Process -Id $__selfStageOwnerPid -ErrorAction SilentlyContinue)
                        }
                        if (-not $__selfStageOwnerAlive) {
                            try { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction Stop } catch {}
                        }
                    }
                # Faithful arg forwarding, independent of this script's param()
                # shape AND of the invocation form. Rebuild the child arg list from
                # $PSBoundParameters (a switch as a bare -Name, else -Name Value), so
                # the staged re-exec carries the SAME action/flags whether the
                # installer was launched via `pwsh -File install.ps1 update` OR the
                # call/`-Command` form `.\install.ps1 update` (the documented
                # interactive form). The old approach -- slicing args after `-File`
                # out of GetCommandLineArgs() -- returned NOTHING for the call form,
                # so the staged child re-ran with the DEFAULT action: a silent no-op
                # that still reported success (#205). All installer args are declared
                # params, so nothing is unbound -- and $args is unavailable in a
                # param()-script under StrictMode, so it is deliberately not consulted.
                $__selfStageFwd = @()
                foreach ($__selfStageK in $PSBoundParameters.Keys) {
                    $__selfStageV = $PSBoundParameters[$__selfStageK]
                    if ($__selfStageV -is [System.Management.Automation.SwitchParameter]) {
                        if ($__selfStageV.IsPresent) { $__selfStageFwd += "-$__selfStageK" }
                    } else {
                        $__selfStageFwd += "-$__selfStageK"
                        $__selfStageFwd += [string]$__selfStageV
                    }
                }
                $env:COPILOT_PLUGIN_INSTALL_STAGED = '1'
                $env:COPILOT_PLUGIN_STAGED_FROM = $__selfStagePayload
                $__selfStageExe = (Get-Process -Id $PID).Path
                # WATCHDOG (#935): the staging parent is already outside the
                # payload and wraps the child's whole lifetime, so it doubles as
                # a watchdog -- launch the staged child, then enforce a deadline.
                # A stalled install (the (4) session-start-hook failure class)
                # self-terminates instead of leaking forever: kill the WHOLE tree
                # (taskkill /T -- Windows' subprocess kill leaves grandchildren)
                # and log. The killed child's stage dir has a dead owner pid, so
                # the next run's pid-guarded reap cleans it; its half-built slot
                # has no completion marker, so it is tossed + rebuilt (retry).
                # The default bounds output inactivity, not a progressing build
                # followed by cutover. Explicit deadline overrides retain their
                # elapsed-time meaning; <=0 disables.
                $__wdDeadline = 480
                $__wdEnvVar = (($__selfStageName -replace '[^A-Za-z0-9]+', '_').ToUpper()) + '_INSTALL_DEADLINE_SEC'
                $__wdRaw = [Environment]::GetEnvironmentVariable($__wdEnvVar)
                if (-not $__wdRaw) { $__wdRaw = $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC }
                if ($__wdRaw) { [void][int]::TryParse([string]$__wdRaw, [ref]$__wdDeadline) }
                $__wdExplicit = [bool]$__wdRaw
                if (Get-Variable -Name 'InstallerWatchdogDefaultApplied' -ValueOnly -ErrorAction SilentlyContinue) {
                    $__wdExplicit = $false
                }
                $__selfStageArgs = (@('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $__selfStagedEntry) + $__selfStageFwd |
                    ForEach-Object {
                        '"' + ([regex]::Replace(
                            [regex]::Replace([string]$_, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1'
                        )) + '"'
                    }) -join ' '
                $__wdStart = New-Object System.Diagnostics.ProcessStartInfo
                $__wdStart.FileName = $__selfStageExe
                $__wdStart.Arguments = $__selfStageArgs
                $__wdStart.WorkingDirectory = $env:USERPROFILE
                $__wdStart.UseShellExecute = $false
                $__wdStart.CreateNoWindow = $true
                $__wdStart.RedirectStandardOutput = $true
                $__wdStart.RedirectStandardError = $true
                $__wdChild = [Diagnostics.Process]::Start($__wdStart)
                # Windows PowerShell must retain the handle before waiting to preserve ExitCode.
                $null = $__wdChild.Handle
                $__wdClock = [Diagnostics.Stopwatch]::StartNew()
                $__wdLastOutput = 0L
                $__wdRootExitAt = -1L
                $__wdExpired = $false
                $__wdFailure = $null
                $__wdOutputCancel = New-Object System.Threading.CancellationTokenSource
                $__wdPipes = @(
                    @{ Stream = $__wdChild.StandardOutput.BaseStream; Sink = [Console]::OpenStandardOutput(); Buffer = (New-Object byte[] 8192); Read = $null; Write = $null; Done = $false },
                    @{ Stream = $__wdChild.StandardError.BaseStream; Sink = [Console]::OpenStandardError(); Buffer = (New-Object byte[] 8192); Read = $null; Write = $null; Done = $false }
                )
                try {
                    foreach ($__wdPipe in $__wdPipes) {
                        $__wdPipe.Read = $__wdPipe.Stream.ReadAsync($__wdPipe.Buffer, 0, $__wdPipe.Buffer.Length)
                    }
                    while ($true) {
                        foreach ($__wdPipe in $__wdPipes) {
                            if ($__wdPipe.Write -and $__wdPipe.Write.IsCompleted) {
                                $null = $__wdPipe.Write.GetAwaiter().GetResult()
                                $__wdPipe.Write = $null
                                $__wdLastOutput = $__wdClock.ElapsedMilliseconds
                                $__wdPipe.Read = $__wdPipe.Stream.ReadAsync($__wdPipe.Buffer, 0, $__wdPipe.Buffer.Length)
                            }
                            if (-not $__wdPipe.Done -and -not $__wdPipe.Write -and $__wdPipe.Read.IsCompleted) {
                                $__wdCount = $__wdPipe.Read.GetAwaiter().GetResult()
                                if ($__wdCount -eq 0) {
                                    $__wdPipe.Done = $true
                                } else {
                                    $__wdLastOutput = $__wdClock.ElapsedMilliseconds
                                    $__wdPipe.Write = $__wdPipe.Sink.WriteAsync(
                                        $__wdPipe.Buffer, 0, $__wdCount, $__wdOutputCancel.Token
                                    )
                                }
                            }
                        }
                        if ($__wdChild.HasExited) {
                            if ($__wdRootExitAt -lt 0) { $__wdRootExitAt = $__wdClock.ElapsedMilliseconds }
                            # Descendants can retain inherited pipes after the installer has completed.
                            if (($__wdPipes[0].Done -and $__wdPipes[1].Done) -or
                                ($__wdClock.ElapsedMilliseconds - $__wdRootExitAt -ge 2000)) { break }
                        } else {
                            $__wdElapsed = $__wdClock.ElapsedMilliseconds
                            if (-not $__wdExplicit) { $__wdElapsed -= $__wdLastOutput }
                            if ($__wdDeadline -gt 0 -and $__wdElapsed -ge ([long]$__wdDeadline * 1000)) {
                                $__wdExpired = $true
                                break
                            }
                        }
                        Start-Sleep -Milliseconds 20
                    }
                } catch {
                    $__wdFailure = $_
                } finally {
                    if ($__wdExpired -or $__wdFailure) {
                        try { & taskkill.exe /PID $__wdChild.Id /T /F 2>&1 | Out-Null } catch {}
                        try { Stop-Process -Id $__wdChild.Id -Force -ErrorAction SilentlyContinue } catch {}
                    }
                    $__wdOutputCancel.Cancel()
                    foreach ($__wdPipe in $__wdPipes) { $__wdPipe.Stream.Dispose() }
                    $__wdOutputCancel.Dispose()
                }
                if ($__wdFailure) { throw $__wdFailure }
                if ($__wdExpired) {
                    $__wdLog = Join-Path (Join-Path $env:USERPROFILE ".$__selfStageName") 'reconcile.err.log'
                    try {
                        $__wdKind = if ($__wdExplicit) { 'elapsed-time' } else { 'output-inactivity' }
                        Add-Content -LiteralPath $__wdLog -Value ("[{0}] WATCHDOG-KILL {1}: install exceeded {2}s {5} deadline (child pid {3}); killed tree. Inspect incoming readiness and selections before retrying. Stage: {4}" -f ((Get-Date).ToUniversalTime().ToString('s') + 'Z'), $__selfStageName, $__wdDeadline, $__wdChild.Id, $__selfStageDir, $__wdKind)
                    } catch {}
                    exit 124
                }
                $__wdChild.WaitForExit()
                exit $__wdChild.ExitCode
            } else {
                throw 'self-stage requires a plugin identity before leaving the payload'
            }
        }
    } catch {
        [Console]::Error.WriteLine("self-stage failed; refusing to run from the replaceable payload: $_")
        exit 1
    }
}
# === end install-contract:v4 self-stage ===

# === install-contract:v4 smoke seam (test-only) -- keep byte-identical ===
# #935 install-flow test hook. When COPILOT_PLUGIN_INSTALL_SMOKE is set, prove
# the self-stage/lock behavior WITHOUT a heavy venv build: this (post-stage)
# process records where it is running from + the recorded marketplace origin,
# then sleeps to simulate a slow/wedged install so a test can assert the
# SINGLETON payload dir stays replaceable meanwhile. Never set in production.
if ($env:COPILOT_PLUGIN_INSTALL_SMOKE) {
    try {
        $__smokePayload = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
        $__smokeName = (Get-Content (Join-Path $__smokePayload 'plugin.json') -Raw | ConvertFrom-Json).name
        $__smokeHome = Join-Path $env:USERPROFILE ".$__smokeName"
        New-Item -ItemType Directory -Force -Path $__smokeHome | Out-Null
        $__smokeSleep = 6
        [void][int]::TryParse([string]$env:COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP, [ref]$__smokeSleep)
        # Optionally spawn a GRANDCHILD sleeper so a watchdog test can prove the
        # WHOLE tree is killed (Windows subprocess-kill leaves grandchildren).
        $__smokeGrandPid = 0
        if ($env:COPILOT_PLUGIN_INSTALL_SMOKE_GRANDCHILD) {
            try {
                $__g = Start-Process -FilePath (Get-Process -Id $PID).Path -PassThru -WindowStyle Hidden `
                    -ArgumentList @('-NoProfile', '-Command', "Start-Sleep -Seconds $([Math]::Max($__smokeSleep, 3600))")
                $__smokeGrandPid = $__g.Id
            } catch {}
        }
        ([ordered]@{
            ran_from     = $PSScriptRoot
            staged_from  = [string]$env:COPILOT_PLUGIN_STAGED_FROM
            staged       = [bool]$env:COPILOT_PLUGIN_INSTALL_STAGED
            working_dir  = [System.IO.Directory]::GetCurrentDirectory()
            child_pid    = $PID
            grandchild_pid = $__smokeGrandPid
        } | ConvertTo-Json -Compress) | Set-Content -LiteralPath (Join-Path $__smokeHome 'smoke.json')
        Start-Sleep -Seconds $__smokeSleep
    } catch {}
    exit 0
}
# === end install-contract:v4 smoke seam ===

# #935: bound uv's per-request network wait so a hung index/download degrades to
# "failed + retryable" rather than wedging the install; the self-stage watchdog
# is the authoritative TOTAL bound, this just shortens single-request stalls.
if (-not $env:UV_HTTP_TIMEOUT) { $env:UV_HTTP_TIMEOUT = '60' }

. (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine\installer-engine.ps1')

if ($env:AGENT_DISPATCH_ALLOW_DOWNGRADE -eq '1') { $Force = $true }

# -- Output helpers (PS5-safe) ------------------------------------------

function Write-Ok      { param([string]$Msg) Write-Host "  [OK]   $Msg" -ForegroundColor Green }
function Write-Skip    { param([string]$Msg) Write-Host "  [SKIP] $Msg" -ForegroundColor Cyan }
function Write-Fail    { param([string]$Msg) Write-Host "  [FAIL] $Msg" -ForegroundColor Red }
function Write-Warn    { param([string]$Msg) Write-Host "  [WARN] $Msg" -ForegroundColor Yellow }
function Write-Step    { param([string]$Msg) Write-Host "  ...    $Msg" -ForegroundColor DarkGray }

# Stable, documented contract (ThomasMichon/copilot-extensions#5066): a file
# containing a single epoch-seconds expiry, present for the duration of a
# live-service update/start lifecycle -- any downstream consumer (a local
# liveness watchdog, a diagnostic tool) can check its content without needing
# any plugin-specific caller-side wrapping. $UpdateMarker itself is set once
# $InstallDir is finalized below; these two functions only reference it at
# call time, so defining them here is safe.
#
# Process-local: true once THIS invocation holds a refcount slot.
$script:UpdateMarkerHeld = $false

# Reference-counted, not single-owner: Invoke-Update holding the marker for
# a long cutover and a separate, brief Invoke-Start both legitimately want
# it live at once, and a single-owner/last-writer-wins scheme would let the
# SHORT invocation's own exit delete the marker while the LONG one is still
# mid-transition -- the marker must stay present until every concurrent
# holder has released its own slot, not just the most recent one. A named
# System.Threading.Mutex (the standard cross-process lock primitive on
# Windows) makes increment/decrement atomic across processes.
#
# `New-Item -Force` the parent directory first: on a fresh or deleted
# install root, $InstallDir itself may not exist yet at the point either
# live-service lifecycle starts (its own provisioning step is what would
# normally create it) -- the marker must not fail BEFORE that provisioning
# ever gets a chance to run.
function Get-UpdateMarkerMutex {
    $name = 'Local\' + ($UpdateMarker -replace '[^a-zA-Z0-9]', '_') + '_refcount'
    return New-Object System.Threading.Mutex($false, $name)
}
function Write-UpdateMarker {
    param([int]$TtlSeconds = $UpdateMarkerTtlDefault)
    if ($script:UpdateMarkerHeld) { return }
    New-Item -ItemType Directory -Force -Path (Split-Path $UpdateMarker -Parent) | Out-Null
    $countPath = "$UpdateMarker.refcount"
    $mutex = Get-UpdateMarkerMutex
    $acquired = $false
    try {
        $acquired = $mutex.WaitOne(10000)
        $count = 0
        if (Test-Path $countPath) {
            $raw = Get-Content -Path $countPath -Raw -ErrorAction SilentlyContinue
            if ($raw) { [int]::TryParse($raw.Trim(), [ref]$count) | Out-Null }
        }
        if ($count -eq 0) {
            # First holder: stamp a fresh marker. A later joiner deliberately
            # does NOT refresh the expiry -- the TTL is a safety-net backstop,
            # not a per-holder renewal lease.
            $expiry = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() + $TtlSeconds
            $tmp = "$UpdateMarker.$([Guid]::NewGuid().ToString('N'))"
            Set-Content -Path $tmp -Value $expiry -NoNewline
            Move-Item -Path $tmp -Destination $UpdateMarker -Force
        }
        $count++
        $tmp2 = "$countPath.$([Guid]::NewGuid().ToString('N'))"
        Set-Content -Path $tmp2 -Value $count -NoNewline
        Move-Item -Path $tmp2 -Destination $countPath -Force
        $script:UpdateMarkerHeld = $true
    } finally {
        if ($acquired) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}
# Releases this invocation's own refcount slot; only the holder that takes
# the count to zero actually removes the marker file, so it stays present
# for the full duration of whichever concurrent transition runs longest.
function Clear-UpdateMarker {
    if (-not $script:UpdateMarkerHeld) { return }
    $script:UpdateMarkerHeld = $false
    $countPath = "$UpdateMarker.refcount"
    $mutex = Get-UpdateMarkerMutex
    $acquired = $false
    try {
        $acquired = $mutex.WaitOne(10000)
        $count = 0
        if (Test-Path $countPath) {
            $raw = Get-Content -Path $countPath -Raw -ErrorAction SilentlyContinue
            if ($raw) { [int]::TryParse($raw.Trim(), [ref]$count) | Out-Null }
        }
        if ($count -gt 0) { $count-- }
        if ($count -le 0) {
            Remove-Item -Path $UpdateMarker -Force -ErrorAction SilentlyContinue
            Remove-Item -Path $countPath -Force -ErrorAction SilentlyContinue
        } else {
            $tmp = "$countPath.$([Guid]::NewGuid().ToString('N'))"
            Set-Content -Path $tmp -Value $count -NoNewline
            Move-Item -Path $tmp -Destination $countPath -Force
        }
    } finally {
        if ($acquired) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

# -- Paths --------------------------------------------------------------

$PluginDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PkgSrcDir = Join-Path $PluginDir 'src\agent_dispatch'
$script:ActionControlsHelper = Join-Path $PSScriptRoot 'action_controls.py'

if (-not $InstallDir) {
    $InstallDir = Join-Path $env:USERPROFILE '.agent-dispatch'
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
$UpdateMarker = Join-Path $InstallDir 'update-in-progress'
$UpdateMarkerTtlDefault = 1200  # 20 min -- generous past any observed real cutover
$legacyInstallDir = [IO.Path]::GetFullPath((Join-Path $env:USERPROFILE '.agent-dispatch'))
$publishLegacyNames = [StringComparer]::OrdinalIgnoreCase.Equals($InstallDir, $legacyInstallDir)
$serviceSuffix = if ($publishLegacyNames) {
    ''
} else {
    $serviceSha = [Security.Cryptography.SHA256]::Create()
    try {
        ([BitConverter]::ToString(
            $serviceSha.ComputeHash(
                [Text.Encoding]::UTF8.GetBytes($InstallDir.ToLowerInvariant())
            )
        )).Replace('-', '').Substring(0, 12).ToLowerInvariant()
    } finally {
        $serviceSha.Dispose()
    }
}
$env:AGENT_DISPATCH_INSTALL_DIR = $InstallDir
$VenvDir  = Join-Path $InstallDir '.venv'
$LocalBin = Join-Path $env:USERPROFILE '.local\bin'

if ($env:OS -eq 'Windows_NT') {
    $VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
} else {
    $VenvPython = Join-Path $VenvDir 'bin/python'
}
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
$TaskName = if ($publishLegacyNames) { 'agent-dispatch' } else { "agent-dispatch-$serviceSuffix" }
$SupervisorTaskName = if ($publishLegacyNames) {
    'agent-dispatch-supervisor'
} else {
    "agent-dispatch-supervisor-$serviceSuffix"
}
$SupervisorProfileDir = Join-Path $InstallDir 'supervisors'
$DefaultPort = 9847
. (Join-Path $PSScriptRoot 'supervisor-lifecycle.ps1')

# === install-contract:v3 versioned-venv (agent-dispatch: .venv-as-junction) ===
# Immutable per-version runtime (#581). Build the venv into versions/<version>
# and make the historical `.venv` path a junction (Windows) / symlink (POSIX)
# into it, so the binstubs, the coordinator + supervisor task launchers, and the
# deploy-manifest -- all of which reference `.venv` -- resolve through the link
# unchanged. LinkDir/LinkPython is the stable `.venv` path (runtime-facing, never
# a versions/<v> absolute a `gc` could remove); VenvDir/VenvPython is the
# versions/<v> slot (build + health-gate + the firewall -Program, which needs the
# RESOLVED image path the running daemon reports). ALWAYS versioned -- the env
# opt-out (COPILOT_EXT_NO_VERSIONED / AGENT_DISPATCH_VERSIONED) and the legacy
# in-place fork are retired; the code below reads neither var.
# scripts/versioned_runtime.py owns the swap + migration + gc.
$LinkDir          = $VenvDir
$LinkPython       = $VenvPython
$VersionedRuntime = $false
$SrcVersion       = $null
# Initialized here, at script scope, unconditionally -- NOT merely inside
# Invoke-VersionedActivate (which only runs at all when $VersionedRuntime
# ends up true below). Install-Runtime/Invoke-Install/Invoke-Update all read
# $script:ActivationSuperseded immediately after their own
# Install-Runtime/Invoke-VersionedActivate call regardless of whether
# versioning actually applies -- a legacy/no-resolved-version run (see
# New-PluginBuildSnapshot's own -BestEffort degrade path a few lines below)
# leaves $VersionedRuntime false, so Invoke-VersionedActivate is never even
# called, and this would otherwise stay a genuinely UNSET variable that
# Set-StrictMode -Version 2.0 throws on at the very first read.
$script:ActivationSuperseded = $false
# Shared timeout for every acquisition of the GLOBAL (version-independent)
# Enter-PluginSnapshotLock -InstallDir $InstallDir lock -- Invoke-
# VersionedActivate's own marker-publish, Invoke-Stamp's marker-publish, and
# Invoke-Update's cutover/coordinator-reconciliation span all contend on this
# IDENTICAL lock. Whichever one of them can legitimately hold it
# LONGEST (a real Invoke-CoordinatorCutover call: zdd.cutover's own
# health_timeout(60s) + drain_timeout(300s) + 60s internal lease-wait slack
# -- see Invoke-CoordinatorCutover's own call site) sets the floor every
# OTHER caller's own timeout must meet -- a shorter one would throw "Timed
# out waiting..." during a perfectly normal long cutover instead of simply
# waiting its turn, since they all share one lock, not independent locks.
$script:GlobalActivationLockTimeoutSeconds = 450
if ($true) {  # always versioned (junction-free marker model; COPILOT_EXT_NO_VERSIONED retired)
    $pyprojForVer = Join-Path $PluginDir 'pyproject.toml'
    if (Test-Path $pyprojForVer) {
        $vl = Select-String -Path $pyprojForVer -Pattern '^\s*version\s*=' | Select-Object -First 1
        if ($vl) { $SrcVersion = ($vl.Line -replace '.*=\s*"([^"]+)".*', '$1') }
    }
    if ($SrcVersion) {
        $VersionedRuntime = $true
        $VenvDir = Join-Path (Join-Path $InstallDir 'versions') $SrcVersion
        if ($env:OS -eq 'Windows_NT') { $VenvPython = Join-Path $VenvDir 'Scripts\python.exe' }
        else { $VenvPython = Join-Path $VenvDir 'bin/python' }
        $LinkDir = $VenvDir
        $LinkPython = $VenvPython
    }
}
# === end install-contract:v3 versioned-venv ===

# === install-contract:v3 versioned-venv helpers (agent-dispatch) ===
function Test-VenvIsLink {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $false }
    try { return [bool]((Get-Item $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) }
    catch { return $false }
}

function Invoke-VersionedActivate {
    <# Activate this version's freshly-built slot as the runtime (write the
       current-version marker; junction-free on Windows). No-op in legacy mode.

       First migration only: a genuine LEGACY real `.venv` dir -- a pre-versioned
       install whose coordinator + supervisor still execute from
       `.venv\Scripts\python.exe` -- must be released before the slot can take
       over, because Windows can't remove a dir a loaded python.exe locks; so stop
       BOTH daemons first. A normal version-bump swaps only the marker (the daemons
       run from their own immutable versions/<v> slot until Invoke-Update cycles
       them), so NO stop is needed.

       #689: gate on the ACTUAL `.venv` path, NOT $LinkDir. The versioned refactor
       repointed $LinkDir at the freshly-built versions/<v> slot -- ALWAYS a real,
       non-link dir -- so the old $LinkDir-based guard was true on EVERY update,
       force-stopping the coordinator + supervisor each time and defeating a
       non-elevated in-place refresh. In the junction-free marker model `.venv` is
       normally absent (the binstub, task launchers, and deploy-manifest all
       resolve the slot through the marker), so this guard is correctly false on a
       normal update.

       Version-ordering guard, UNDER a GLOBAL ($InstallDir-only, cross-version)
       lock: Install-Runtime's own buildMutex is deliberately VERSION-scoped (a
       wedged build for one version must never block an unrelated install of a
       different version), so two DIFFERENT versions can legitimately build and
       reach this activation call fully concurrently, each under its own
       independent lock. Without a cross-version check right here, a slower
       OLDER-version build that started first could still finish (and call
       activate) AFTER a faster NEWER-version build already activated, silently
       overwriting `current-version` with a regression -- versioned_runtime.py's
       own `activate` performs no version comparison of its own. Mirrors
       Invoke-Stamp's identical marker-publication guard (same lock scope,
       same Test-VersionLt comparison, same -Force/AGENT_DISPATCH_ALLOW_DOWNGRADE
       override for a deliberate rollback) -- read the currently-active version
       INSIDE the lock so this observes the true latest publish, not a stale
       snapshot read before acquiring it.

       Skipping the marker write alone is NOT enough: $script:ActivationSuperseded
       is a POINT-IN-TIME signal set here, at the moment this call either skips or
       succeeds -- it is NOT, by itself, a sufficient guarantee for a caller that
       acts LATER (manifest write, coordinator cutover): this invocation can
       genuinely WIN its own activation (nothing newer was current yet), release
       this lock, and only THEN have a separate, slower-to-build newer version
       activate before this invocation reaches its own downstream action -- this
       lock only serializes the compare-then-publish step itself, it cannot
       serialize everything a caller does afterward. Callers must re-validate LIVE
       immediately before acting via Test-ActivationSupersededNow (below) rather
       than trusting this variable alone -- Install-Runtime, Invoke-Install, and
       Invoke-Update all call it immediately before their own remaining steps
       (manifest/verify/PATH/pivot; coordinator cutover) rather than proceeding as
       if this invocation's own $VenvPython/$LinkPython were the one that's
       actually live -- otherwise a superseded (older) invocation would still
       publish its own manifest over the newer one's, or drive
       `Invoke-CoordinatorCutover`/`Confirm-CoordinatorRunning` from its own stale
       build, rolling back or misreporting the coordinator even though activation
       itself was correctly skipped (or was correctly accepted at the time, then
       overtaken). #>
    $script:ActivationSuperseded = $false
    if (-not $VersionedRuntime) { return $true }
    $activateMutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -TimeoutSeconds $script:GlobalActivationLockTimeoutSeconds
    try {
        Assert-SourceRuntime
        $currentActive = Get-VersionedCurrent
        # Dual-authority comparison baseline, mirroring Invoke-Stamp's own
        # guard: stamped-version is a SEPARATE authority a concurrent
        # `stamp` action can publish WITHOUT ever activating (current-version
        # stays untouched) -- comparing against current-version alone would
        # let a delayed OLDER install still activate and overwrite
        # current-version even though a NEWER version is already the
        # intended/stamped one, stranding that newer snapshot. Read
        # stamped-version directly (no interpreter needed, same marker-read
        # pattern used throughout this file) and activate against whichever
        # of the two authorities is actually newer.
        $activateStamped = $null
        $activateStampedPath = Join-Path $InstallDir 'stamped-version'
        if (Test-Path $activateStampedPath) {
            $activateStamped = (Get-Content -Path $activateStampedPath -Raw -ErrorAction SilentlyContinue)
            if ($activateStamped) { $activateStamped = $activateStamped.Trim() }
        }
        $newestPublished = $currentActive
        if ($activateStamped -and ((-not $newestPublished) -or (Test-VersionLt -A $newestPublished -B $activateStamped))) {
            $newestPublished = $activateStamped
        }
        if ($newestPublished -and (Test-VersionLt -A $SrcVersion -B $newestPublished) -and -not $Force) {
            Write-Skip "Not activating: source $SrcVersion is older than already-published $newestPublished (a newer build activated or stamped first; -Force to override)"
            $script:ActivationSuperseded = $true
            return $true
        }
        $actions = @('runtime-activation', 'coordinator-replacement')
        if (-not (Get-Variable PreserveSupervisors -ValueOnly -ErrorAction SilentlyContinue)) {
            $actions += 'supervisor-reconcile'
        }
        Assert-DispatchActions $actions
        $legacyVenv = Join-Path $InstallDir '.venv'
        if ((Test-Path $legacyVenv) -and -not (Test-VenvIsLink $legacyVenv)) {
            if ($RequireGracefulCutover) {
                throw 'Required graceful cutover cannot migrate a real legacy .venv without stopping residents; no process stop attempted.'
            }
            Write-Step 'Releasing legacy .venv for versioned migration (stopping coordinator + supervisor)...'
            try { Stop-DispatchProcess -Subcommand serve | Out-Null } catch {}
            try { Retire-SupervisorProcesses | Out-Null } catch {}
        }
        Assert-DispatchActions @('runtime-activation')
        $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
        $py = if (Test-Path $VenvPython) { $VenvPython } else { $LinkPython }
        & $py $vr --root $InstallDir --link-name '.venv' activate $SrcVersion --no-link 2>&1 |
            ForEach-Object { Write-Step $_ }
        if ($LASTEXITCODE -ne 0) {
            Write-Fail "Failed to activate versioned venv (.venv -> versions/$SrcVersion)"
            return $false
        }
        $script:ReplacedServiceGeneration = $currentActive
        Write-Ok "Runtime version $SrcVersion active (.venv -> versions/$SrcVersion)"
        return $true
    } finally {
        [void]$activateMutex.ReleaseMutex()
        $activateMutex.Dispose()
    }
}

function Get-VersionedCurrent {
    if (-not $VersionedRuntime) { return '' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path $LinkPython) { $LinkPython } elseif (Test-Path $VenvPython) { $VenvPython } else { $null }
    if (-not $py) { return '' }
    $out = & $py $vr --root $InstallDir --link-name '.venv' current 2>$null
    return ("$out").Trim()
}

function Test-ActivationSupersededNow {
    <# True iff THIS invocation should NOT proceed with its own downstream
       publication/cutover -- re-validated LIVE at the moment of the call, not
       merely a replay of Invoke-VersionedActivate's own point-in-time
       $script:ActivationSuperseded snapshot. That snapshot alone is
       insufficient: this invocation can genuinely WIN its own (lock-protected)
       activation -- nothing newer was current yet -- release the lock, and
       only THEN have a separate, slower-to-build newer version activate before
       this invocation reaches Write-Manifest or Invoke-CoordinatorCutover.
       Re-reading Get-VersionedCurrent here catches that window too: if the
       live current version has since moved on to something other than this
       invocation's own $SrcVersion, treat it as superseded regardless of how
       the earlier activation call itself went. #>
    if (-not $VersionedRuntime) { return $false }
    if ($script:ActivationSuperseded) { return $true }
    $now = Get-VersionedCurrent
    return [bool]($now -and ($now -ne $SrcVersion))
}

function Invoke-VersionedGc {
    param([string]$KeepPrev)
    if (-not $VersionedRuntime) { return }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path $LinkPython) { $LinkPython } elseif (Test-Path $VenvPython) { $VenvPython } else { $null }
    if (-not $py) { return }
    $gcArgs = @($vr, '--root', $InstallDir, '--link-name', '.venv', 'gc', '--protect-pids')
    if ($KeepPrev) { $gcArgs += @('--keep', $KeepPrev) }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $py @gcArgs 2>&1 | ForEach-Object { Write-Step "gc: $_" }
    $ErrorActionPreference = $prevEAP
}
# === end install-contract:v3 versioned-venv helpers ===
function Remove-ConsoleTrampolines {
    <# Strip the uv-regenerated Scripts\<name>.exe console-script trampolines from
       the venv after install. They are unsigned, zero-reputation PEs that Smart
       App Control blocks (CodeIntegrity 3077); nothing launches them (binstubs,
       services, and probes all use "python.exe -m <pkg>"), so remove every
       agent-*.exe. Best-effort -- rename a locked copy aside, then sweep stale
       stashes. Windows-only: POSIX console scripts are the sanctioned launch
       path and must be preserved. #>
    param([Parameter(Mandatory)][string]$VenvDir)
    if ($env:OS -ne 'Windows_NT') { return }
    $scriptsDir = Join-Path $VenvDir 'Scripts'
    if (-not (Test-Path $scriptsDir)) { return }
    Get-ChildItem (Join-Path $scriptsDir 'agent-*.exe') -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            Remove-Item $_.FullName -Force -ErrorAction Stop
        } catch {
            try { Rename-Item $_.FullName "$($_.FullName).old-$(Get-Date -Format yyyyMMddHHmmss)" -ErrorAction Stop } catch {}
        }
    }
    Get-ChildItem (Join-Path $scriptsDir 'agent-*.exe.old-*') -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue }
}
# === end install-contract:v3 strip-trampolines ===

# === install-contract:v3 source-kind -- keep byte-identical across plugins ===
# Vendored under the Copilot CLI installed-plugins dir => marketplace;
# anything else (a git checkout) => local.
# === install-contract:v4 marker/toss helpers (#935) ===
function Get-BootstrapPython {
    param([switch]$ExternalOnly)
    if ($WheelProfile) { return $WheelPython }
    # A valid signed 3.10 runtime selection need not support the 3.11
    # source/construction helpers; keep those choices independent.
    $probe = @'
import json,sys
assert sys.version_info >= (3,11)
if sys.argv[2] == '1':
    from pathlib import Path
    python = Path(sys._base_executable).resolve(strict=True)
    root = Path(sys.argv[3]).absolute()
    assert '..' not in root.parts
    assert all(not python.is_relative_to(boundary) for boundary in (root, root.resolve()))
print(json.dumps(sys._base_executable if sys.argv[1] == 'base' else sys.executable))
'@
    $mode = if ($ExternalOnly) { 'base' } else { 'executable' }
    $resolve = {
        param([string]$Candidate, [bool]$RequireExternal = $false)
        if (-not $Candidate -or $Candidate -match '[\\/]WindowsApps[\\/]') { return $null }
        try {
            $nativeError = ''
            $output = Invoke-Hidden -FilePath $Candidate -ArgList @(
                '-I', '-S', '-B', '-c', $probe, $mode,
                $(if ($RequireExternal) { '1' } else { '0' }), $InstallDir
            ) -ErrorOutput ([ref]$nativeError)
            if ($LASTEXITCODE -eq 0) {
                $selected = ($output | Out-String) | ConvertFrom-Json
                if ($selected -and $selected -notmatch '[\\/]WindowsApps[\\/]' -and
                    (Test-Path -LiteralPath $selected -PathType Leaf)) { return $selected }
            }
        } catch { }
        return $null
    }
    $preferred = Get-Variable DispatchBootstrapPython -Scope Script -ValueOnly -ErrorAction SilentlyContinue
    $selected = & $resolve $preferred
    if ($selected) { return $selected }
    $selected = & $resolve (Resolve-DispatchBasePython)
    if ($selected) { return $selected }
    $bootstrapAction = if ($ExternalOnly) { 'uninstall' } else { $Action }
    $bootstrapDirectory = [IO.Path]::GetFullPath(
        (Split-Path -Parent $script:InstallerDependencyPolicy)
    )
    $bootstrapRoot = [IO.Path]::GetFullPath($InstallDir)
    $cached = Get-Variable DispatchManagedBootstrapCache -Scope Script -ValueOnly -ErrorAction SilentlyContinue
    if ($cached -and $cached.Directory -ceq $bootstrapDirectory -and
        $cached.Root -ceq $bootstrapRoot -and $cached.Action -ceq $bootstrapAction -and
        $cached.External -eq [bool]$ExternalOnly) {
        $requireExternal = $ExternalOnly -or $bootstrapAction -in @('uninstall', 'broker-remove')
        $selected = & $resolve $cached.Python $requireExternal
        if ($selected) { return $selected }
        $script:DispatchManagedBootstrapCache = $null
    }
    $selected = Resolve-NativeBootstrapPython -MinimumMinor 11 -Action $bootstrapAction -Root $InstallDir `
        -BootstrapDirectory $bootstrapDirectory
    if ($selected) {
        $script:DispatchManagedBootstrapCache = [pscustomobject]@{
            Python = $selected; Directory = $bootstrapDirectory; Root = $bootstrapRoot
            Action = $bootstrapAction; External = [bool]$ExternalOnly
        }
    }
    return $selected
}

function Assert-DispatchActions {
    param([Parameter(Mandatory)][string[]]$Actions)
    try {
    $names = $Actions -join ', '
    # Preserve Python-free stamping only after proving explicit policy absence.
    $policy = Join-Path $InstallDir 'action-controls.json'
    $paths = @()
    $path = $policy
    do {
        $paths = @($path) + $paths
        $parent = [IO.Path]::GetDirectoryName($path)
        $path = if ($parent) { $parent } else { '' }
    } while ($path)
    foreach ($path in $paths) {
        try { $attributes = [IO.File]::GetAttributes($path) }
        catch [IO.FileNotFoundException] { return }
        catch [IO.DirectoryNotFoundException] { return }
        catch {
            throw "[agent-dispatch] Action policy prerequisite failed for ${names}: cannot establish policy absence at ${path}: $($_.Exception.Message)"
        }
        if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "[agent-dispatch] Action policy prerequisite failed for ${names}: linked policy path at $path"
        }
        if ($path -cne $policy -and -not ($attributes -band [IO.FileAttributes]::Directory)) {
            throw "[agent-dispatch] Action policy prerequisite failed for ${names}: policy ancestor is not a directory: $path"
        }
    }
    if (-not (Test-Path -LiteralPath $script:ActionControlsHelper -PathType Leaf)) {
        throw "[agent-dispatch] Action policy prerequisite unavailable for ${names}: read-only helper is missing"
    }
    $python = Get-BootstrapPython
    if (-not $python -or -not [IO.Path]::IsPathRooted($python) -or
        -not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw "[agent-dispatch] Action policy prerequisite unavailable for ${names}: absolute Python interpreter is missing"
    }
    $arguments = @('-I', '-B', $script:ActionControlsHelper, '--root', $InstallDir)
    foreach ($name in $Actions) { $arguments += @('--action', $name) }
    $diagnostic = ''
    $output = Invoke-Hidden -FilePath $python -ArgList $arguments -ErrorOutput ([ref]$diagnostic)
    $code = $LASTEXITCODE
    if ($diagnostic) { [Console]::Error.Write($diagnostic) }
    if ($code -ne 0) {
        throw "[agent-dispatch] Required action policy refused ${names} (exit $code): $output$diagnostic"
    }
    try { $decision = $output | ConvertFrom-Json -ErrorAction Stop }
    catch { throw "[agent-dispatch] Invalid action policy response for ${names}: $($_.Exception.Message)" }
    if ($decision.ok -isnot [bool] -or -not $decision.ok) {
        throw "[agent-dispatch] Action policy did not admit ${names}: $output"
    }
    } catch {
        # Callable guards still throw; only the installer boundary maps this to exit 3.
        $_.Exception.Data['AgentDispatch.ActionPolicyRefusal'] = $true
        throw
    }
}

function Assert-InstallActions {
    if ($Action -in @('install', 'update', 'provision', 'restore')) {
        if ($Action -eq 'update' -and
            (Get-Variable PreserveSupervisors -ValueOnly -ErrorAction SilentlyContinue)) {
            Assert-DispatchActions @('runtime-activation', 'coordinator-replacement')
        } else {
            Assert-DispatchActions @('runtime-activation', 'coordinator-replacement', 'supervisor-reconcile')
        }
    } elseif ($Action -eq 'stamp') {
        Assert-DispatchActions @('runtime-activation')
    }
}

function Get-PayloadHash {
    if ($NativeWheelSelection) {
        return (Get-NativeWheelSelection -Python $WheelPython `
            -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-dispatch' `
            -Expected $NativeWheelSelection).payload_hash
    }
    if (Get-Variable -Name SourceRuntimeIdentity -Scope Script -ValueOnly -ErrorAction SilentlyContinue) {
        Assert-SourceRuntime
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            return (-join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($script:SourceRuntimeIdentity)) |
                ForEach-Object { $_.ToString('x2') }))
        } finally { $sha.Dispose() }
    }
    $python = Get-BootstrapPython -ExternalOnly
    if (-not $python) { throw 'Input fingerprint requires the construction bootstrap Python' }
    $probe = @'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import installer_dependency_policy as policy
sys.modules["tomllib"] = policy._toml_parser()
import installer_engine as engine
print(engine.runtime.fingerprint_source(engine._source_files(engine._package_roots(Path(sys.argv[2])))))
'@
    $nativeError = ''
    $output = Invoke-Hidden -FilePath $python -ArgList @(
        '-I', '-B', '-c', $probe, $ScriptDir, $PluginDir
    ) -ErrorOutput ([ref]$nativeError)
    if ($LASTEXITCODE -ne 0) { throw "Runtime input fingerprint failed: $output$nativeError" }
    $digest = ($output | Out-String).Trim()
    if ($digest -cnotmatch '^[0-9a-f]{64}$') { throw 'Invalid runtime input fingerprint' }
    return $digest
}

function Invoke-VersionedSlotClean {
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython -ExternalOnly
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I $vr --root $InstallDir construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $wheelOptions = Get-NativeWheelConstructionOptions -Profile $WheelProfile `
        -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-dispatch' `
        -Uv $WheelUv -HealthModule 'agent_dispatch' -Repair:$Force
    $script:RuntimeConstructionReuse = Start-RuntimeConstruction `
        -Python $py -Helper $vr -Root $InstallDir -Version $SrcVersion `
        -PayloadHash (Get-PayloadHash) -LinkName (Split-Path -Leaf $LinkDir) @wheelOptions
    if ($NativeWheelSelection) {
        Set-NativeWheelRuntimeVersion -Root $InstallDir -Version $script:RuntimeConstructionSession.Version
    }
    Assert-SourceRuntime
}

function Invoke-VersionedMarkComplete {
    param([string]$PayloadHash = '')
    Assert-SourceRuntime
    $actualHash = Get-PayloadHash
    if ($PayloadHash -and $PayloadHash -ne $actualHash) {
        throw 'Payload changed during construction; completion refused'
    }
    Complete-RuntimeConstruction -PayloadHash $actualHash -RetainHelpers
    return $true
}

# === end install-contract:v4 marker/toss helpers ===

function Get-SourceKind {
    param([string]$PluginPath)
    # #935: when the installer self-staged out of the marketplace payload, its
    # live path is a throwaway stage dir, so infer the kind from the ORIGINAL
    # payload path the self-stage prologue recorded (else the current path).
    $__srcPath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginPath }
    if (($__srcPath -replace '\\', '/') -match '/\.copilot/installed-plugins/') {
        return 'marketplace'
    }
    return 'local'
}
# === end install-contract:v3 source-kind ===

function Get-GitInfo {
    param([string]$Path)
    try {
        $commit = git -C $Path rev-parse --short HEAD 2>$null
        $branch = git -C $Path rev-parse --abbrev-ref HEAD 2>$null
        $dirty = $false
        if (git -C $Path status --porcelain 2>$null) { $dirty = $true }
        return @{
            commit = $(if ($commit) { $commit } else { 'unknown' })
            branch = $(if ($branch) { $branch } else { 'unknown' })
            dirty  = $dirty
        }
    } catch {
        return @{ commit = 'unknown'; branch = 'unknown'; dirty = $false }
    }
}

# -- Version helpers + downgrade guard (parity with agent-bridge #1790) ------

function Get-InstalledVersion {
    if (-not (Test-Path $LinkPython)) { return $null }
    try {
        $v = & $LinkPython -c 'from importlib.metadata import version; print(version("agent-dispatch"))' 2>$null
        if ($LASTEXITCODE -eq 0 -and $v) { return $v.Trim() }
    } catch {}
    return $null
}

function Get-SourceVersion {
    $manifest = Join-Path $PluginDir 'plugin.json'
    if (-not (Test-Path $manifest)) { return $null }
    $m = Select-String -Path $manifest -Pattern '"version"\s*:\s*"([^"]+)"' | Select-Object -First 1
    if ($m) { return ($m.Line -replace '.*"version"\s*:\s*"([^"]+)".*', '$1') }
    return $null
}

# Integer tuple from a version (extract every run of digits). [0,1,0,19] for
# 0.1.0-dev19. Compared element-wise so the devN build stream orders correctly.
function Get-VerTuple {
    param([string]$v)
    $nums = [regex]::Matches($v, '\d+') | ForEach-Object { [int]$_.Value }
    return , @($nums)
}

function Test-VersionLt {
    param([string]$A, [string]$B)
    $A = $A -replace '[+.]source\..*$', ''
    $B = $B -replace '[+.]source\..*$', ''
    if ($A -eq $B) { return $false }
    $ta = Get-VerTuple $A; $tb = Get-VerTuple $B
    $n = [Math]::Max($ta.Count, $tb.Count)
    for ($i = 0; $i -lt $n; $i++) {
        $aHas = $i -lt $ta.Count
        $bHas = $i -lt $tb.Count
        # A version that ran out of components here (e.g. "0.2.0" vs
        # "0.2.0-dev1") is the finished release; a release outranks any
        # devN pre-release build of the same prefix -- mirrors
        # install.sh's own _version_lt (#377's same false-positive class:
        # treating a missing component as 0 here would make "0.2.0" sort
        # as OLDER than "0.2.0-dev1", silently blocking a legitimate
        # dev-to-release promotion).
        if (-not $aHas) { return $false }
        if (-not $bHas) { return $true }
        $x = $ta[$i]; $y = $tb[$i]
        if ($x -lt $y) { return $true }
        if ($x -gt $y) { return $false }
    }
    return $false
}

function Invoke-DowngradeGuard {
    $installed = Get-InstalledVersion
    if (-not $installed) { return }
    $source = Get-SourceVersion
    if (-not $source) {
        Write-Warn 'Could not read source version from plugin.json -- skipping downgrade guard'
        return
    }
    if (Test-VersionLt -A $source -B $installed) {
        if ($Force) {
            Write-Warn "Downgrade $installed -> $source forced (-Force / AGENT_DISPATCH_ALLOW_DOWNGRADE)"
            return
        }
        Write-Host ''
        Write-Fail "Refusing to downgrade agent-dispatch: installed $installed > source $source"
        Write-Fail 'This checkout is OLDER than the deployed runtime. Use the sanctioned path:'
        Write-Fail '    test-chamber services agent-dispatch update'
        Write-Fail 'Or override intentionally (deliberate rollback):'
        Write-Fail "    install.ps1 -Action $Action -Force"
        Write-Host ''
        exit 1
    }
}

# -- Runtime install (venv + package + binstub + manifest + verify + pivot) --

function Resolve-VendoredLib {
    param(
        [Parameter(Mandatory)][string]$LibName,
        # Where candidate 1 looks for libs/<name> -- the durable build
        # snapshot during a real install (see New-PluginBuildSnapshot),
        # defaulting to the live $PluginDir for any other caller.
        [string]$LibRoot = $PluginDir
    )
    # 1. Vendored inside agent-dispatch (marketplace install layout)
    $candidate = Join-Path $LibRoot "libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }
    if (Get-Variable -Name SourceRuntimeIdentity -Scope Script -ValueOnly -ErrorAction SilentlyContinue) {
        throw "Source-qualified payload is missing a required vendored dependency: $LibName"
    }
    # 2. Relative path (git checkout layout) -- always against the REAL
    # $PluginDir (not $LibRoot): a snapshot is a flat copy with no `../../libs`
    # sibling, so this candidate only ever makes sense against the true,
    # on-disk checkout location.
    $candidate = Join-Path $PluginDir "..\..\libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }
    # 3. Git repo registry (~/.git-repos) -- use Python for safe YAML parsing
    $gitRepos = Join-Path $env:USERPROFILE '.git-repos'
    if (Test-Path $gitRepos) {
        try {
            $result = & python3 -c @"
import pathlib, os
try:
    import yaml
except ImportError:
    raise SystemExit(1)
reg = yaml.safe_load(pathlib.Path.home().joinpath('.git-repos').read_text())
repo = (reg or {}).get('repos', {}).get('copilot-extensions', {})
if repo:
    p = repo.get('path', os.path.join(reg.get('srcroot', ''), 'copilot-extensions'))
    p = os.path.expanduser(p)
    lib = os.path.join(p, 'libs', '$LibName')
    if os.path.isfile(os.path.join(lib, 'pyproject.toml')):
        print(lib)
        raise SystemExit(0)
raise SystemExit(1)
"@ 2>$null
            if ($LASTEXITCODE -eq 0 -and $result) {
                return $result.Trim()
            }
        } catch { }
    }
    # 4. Common checkout path (repo exists but registry absent/stale)
    $candidate = Join-Path $env:USERPROFILE "src\copilot-extensions\libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }
    return $null
}

# zero-downtime graceful-cutover primitives (module ``zdd``).
function Resolve-Zdd {
    param([string]$LibRoot = $PluginDir)
    return (Resolve-VendoredLib -LibName 'zdd' -LibRoot $LibRoot)
}

# Check if the zdd cutover lib is already importable in the venv.
function Test-ZddInstalled {
    if (-not (Test-Path $VenvPython)) { return $false }
    & $VenvPython -c 'from zdd.cutover import CutoverOrchestrator' 2>$null
    return $LASTEXITCODE -eq 0
}

function Remove-PluginBuildArtifacts {
    <# Installing FROM the pristine payload directory ($PluginDir, under the
       plugin install root) leaves setuptools' own build/ + *.egg-info staging
       behind IN that tree. Left in place, a stale build/ can silently shadow
       fresh src/ on a later install if setuptools' incremental-build mtime
       check decides nothing "changed" -- confirmed live on POSIX
       (copilot-extensions#3444): a truncated recipes_cli.py shipped this way
       and crash-looped a production daemon for ~8h.

       Every vendored `[tool.uv.sources]` workspace path dep under
       libs/<name>/ (agent-procutil, zdd, dropin-registry, ...) is its OWN
       independent setuptools build root and accumulates the identical
       residue -- confirmed live: a stale libs/agent-procutil/build/lib
       silently shipped a version of agent_procutil missing a since-added
       function even after a fully clean `uv cache clean` + a forced
       rebuild, because every rebuild kept reading the stale build/lib copy
       instead of the fresh src/ underneath it (uv's cache only governs its
       own wheels, not a stale artifact sitting directly in the source tree
       uv builds FROM).

       Shared by BOTH the standalone zdd pre-install (which runs before the
       main package install below) and that main install's own scrub --
       the zdd pre-install builds from the exact same libs/zdd/ tree and is
       equally vulnerable if it runs first without this.

       -ExtraDir (optional): Resolve-Zdd/Resolve-VendoredLib can also
       resolve to a checkout/registry path OUTSIDE $PluginDir entirely (a
       sibling copilot-extensions checkout, not the marketplace-installed
       payload) -- $PluginDir/libs/* scrubbing never reaches that tree, so
       the standalone zdd pre-install passes its own resolved $ZddDir here
       too. #>
    param([string]$PluginDir, [string]$ExtraDir)
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue `
        (Join-Path $PluginDir 'build'), `
        (Join-Path $PluginDir '*.egg-info'), `
        (Join-Path (Join-Path $PluginDir 'src') '*.egg-info')
    # Directory names under libs/ don't map 1:1 to package names (e.g.
    # agent-zdd -> libs/zdd), so glob every immediate child rather than
    # trying to enumerate them.
    $libsDir = Join-Path $PluginDir 'libs'
    if (Test-Path -LiteralPath $libsDir) {
        Get-ChildItem -LiteralPath $libsDir -Directory -ErrorAction SilentlyContinue |
            ForEach-Object {
                Remove-Item -Recurse -Force -ErrorAction SilentlyContinue `
                    (Join-Path $_.FullName 'build'), `
                    (Join-Path $_.FullName '*.egg-info'), `
                    (Join-Path (Join-Path $_.FullName 'src') '*.egg-info')
            }
    }
    if ($ExtraDir -and $ExtraDir -ne $PluginDir) {
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue `
            (Join-Path $ExtraDir 'build'), `
            (Join-Path $ExtraDir '*.egg-info'), `
            (Join-Path (Join-Path $ExtraDir 'src') '*.egg-info')
    }
}

function Publish-FileAtomically {
    <# Atomically replace (or first-create) a marker file -- ported from
       agent-machines' own scripts/init.ps1 (same helper, same semantics).
       Invoke-Stamp's payload-dir/stamped-version markers are read by the
       self-provisioning binstub OUTSIDE any lock, so a plain WriteAllText
       could be observed mid-write (a torn, partially-written file) by a
       racing reader. #>
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Content,
        [Parameter(Mandatory)]$Encoding
    )
    # File.Replace requires fully-qualified paths -- a relative path throws
    # "The path is not of a legal form."
    $fullPath = [IO.Path]::GetFullPath($Path)
    $tmp = "$fullPath.tmp-$PID"
    [System.IO.File]::WriteAllText($tmp, $Content, $Encoding)
    for ($attempt = 1; $true; $attempt++) {
        try {
            if (Test-Path -LiteralPath $fullPath) {
                $backup = "$fullPath.bak-$PID"
                [System.IO.File]::Replace($tmp, $fullPath, $backup)
                Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
            } else {
                # Two racing first-time installs can both pass the Test-Path
                # check above before either publishes. Omit -Force here: a
                # plain Move-Item throws if a concurrent writer created the
                # destination in that gap, instead of silently -Force
                # deleting+recreating the very no-file window this helper
                # exists to prevent. Caught below and retried, which
                # re-checks Test-Path and takes the safe Replace() branch.
                Move-Item -LiteralPath $tmp -Destination $fullPath
            }
            return
        } catch {
            if ($attempt -ge 20) { throw }
            Start-Sleep -Milliseconds 15
        }
    }
}

function Publish-ServiceLauncher {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Content
    )
    $fullPath = [IO.Path]::GetFullPath($Path)
    # Serialize comparison and replacement with other installer publications.
    # An unchanged script may be held open without write/delete sharing.
    $mutex = Enter-PluginSnapshotLock -InstallDir ([IO.Path]::GetDirectoryName($fullPath)) `
        -TimeoutSeconds $script:GlobalActivationLockTimeoutSeconds
    try {
        $encoding = New-Object Text.UTF8Encoding($false)
        if ([IO.File]::Exists($fullPath) -and
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($fullPath)) -ceq
            [Convert]::ToBase64String($encoding.GetBytes($Content))) {
            return
        }
        try {
            Publish-FileAtomically -Path $fullPath -Content $Content -Encoding $encoding
        } catch {
            $publicationError = $_
            $ioError = $_.Exception
            while ($ioError.InnerException) { $ioError = $ioError.InnerException }
            if (($ioError.HResult -band 0xffff) -notin @(32, 33) -or
                -not $script:ReplacedServiceGeneration -or -not $SrcVersion -or
                $script:ReplacedServiceGeneration -eq $SrcVersion -or
                -not (Test-Path -LiteralPath $VenvPython)) {
                throw $publicationError
            }
            # The activation mutex remains held across native identity/role/
            # generation checks, exact central retirement and actual publication.
            $previousPreference = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                $result = @(& $VenvPython -I -m agent_dispatch.launcher_replacement `
                    --install-dir $InstallDir --launcher $fullPath --incoming $SrcVersion `
                    --outgoing $script:ReplacedServiceGeneration 2>&1)
                $retirementCode = $LASTEXITCODE
            } finally { $ErrorActionPreference = $previousPreference }
            if ($retirementCode -ne 0) {
                Write-Warn "Service launcher conflict remains at ${fullPath}: $($result -join ' ')"
                throw $publicationError
            }
            Publish-FileAtomically -Path $fullPath -Content $Content -Encoding $encoding
        }
    } catch {
        throw "Service launcher publication failed at ${fullPath}: $($_.Exception.Message)"
    } finally {
        $mutex.ReleaseMutex()
        $mutex.Dispose()
    }
}

function Enter-PluginSnapshotLock {
    <# Serializes a critical section against concurrent invocations (two
       near-simultaneous install/stamp actions) under one named mutex keyed
       by $InstallDir (and, for the build-lifecycle scope, $Version too) --
       mirrors agent-machines' own Enter-StampLock
       (plugins/agent-machines/scripts/init.ps1) in a distinct namespace.

       Tries the "Global\" namespace first (serializes across EVERY
       session on the machine, not just the caller's own) and falls back
       to the pre-existing "Local\" namespace (this session only) when
       creating a Global object fails -- a standard, non-elevated user
       lacks the SeCreateGlobalPrivilege Windows requires to CREATE (not
       merely open) one, so unconditionally requiring "Global\" would
       break lock acquisition outright for ordinary users. This is a
       strict best-effort widening: a "Local\"-only installer invocation
       launched from a different session (e.g. the coordinator's own
       Scheduled Task, often a different session than an interactive
       sessionStart hook) would otherwise acquire its own independent
       mutex instance and silently defeat this whole lock-ordering
       contract; the fallback never regresses below that pre-existing
       floor, it only widens the common case where the privilege is
       available.

       Two DISTINCT locks share this one implementation (different keys,
       each independently thread-affine reentrant within its own scope):

       - VERSION-SCOPED (pass -Version): New-PluginBuildSnapshot's own
         (short) check/copy/publish sequence, and Install-Runtime's WIDER
         span from snapshot resolution through the end of the actual
         package install, both keyed by $InstallDir + $Version together.
         Without the first, two callers could both observe no valid
         snapshot, each finish their own temp copy, and the LATER
         publisher's rename-aside step would retire the snapshot the
         EARLIER caller already returned and may still be actively
         building from. Without the second, two same-version callers could
         both take the snapshot-reuse fast path and then concurrently
         scrub/rebuild PEP 517 artifacts (build/, *.egg-info) under the
         SAME shared $BuildSrcDir. Scoping this lock BY VERSION (not just
         $InstallDir) is deliberate: a wedged build backend for one
         version -- the exact failure mode this whole mechanism tolerates
         -- must never block an unrelated install of a DIFFERENT,
         newer version from acquiring its own independent lock.

       - GLOBAL, $InstallDir-only (omit -Version): Invoke-Stamp's own
         outer span covering BOTH marker publications. This one genuinely
         needs cross-version visibility -- its whole purpose is comparing
         against whatever stamped-version is CURRENTLY published,
         regardless of which version last held it, to stop a
         delayed/preempted OLDER stamp from overwriting a NEWER one's
         markers. This span is always short (file writes only, no venv/uv
         build work), so cross-version contention here is a non-issue.

       -TimeoutSeconds defaults to 20s (comfortably covers both the short
       snapshot-only and marker-publication scopes); Install-Runtime's own
       wider, version-scoped acquisition passes a much larger value, since
       a real venv+package build this lock can now span takes ~30-120s on
       its own (see Deploy-SelfProvisioningBinstub's own first-use
       provisioning estimate) -- the default would almost certainly time
       out under any genuinely concurrent SAME-version build otherwise. #>
    param(
        [Parameter(Mandatory)][string]$InstallDir,
        [string]$Version,
        [int]$TimeoutSeconds = 20
    )
    $key = if ($Version) { "$($InstallDir.ToLowerInvariant())|$Version" } else { $InstallDir.ToLowerInvariant() }
    $hash = [BitConverter]::ToString(
        [Security.Cryptography.SHA256]::Create().ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($key)
        )
    ).Replace('-', '').Substring(0, 24)
    $mutex = $null
    if ($env:OS -eq 'Windows_NT') {
        try {
            $mutex = New-Object Threading.Mutex($false, "Global\CopilotExtensions.AgentDispatch.Snapshot.$hash")
        } catch [UnauthorizedAccessException] {
            # Caller lacks SeCreateGlobalPrivilege (the common case for a
            # standard, non-elevated user) -- fall back to the pre-existing
            # session-scoped namespace rather than failing the install.
            $mutex = $null
        }
        if (-not $mutex) {
            $mutex = New-Object Threading.Mutex($false, "Local\CopilotExtensions.AgentDispatch.Snapshot.$hash")
        }
    } else {
        $mutex = New-Object Threading.Mutex($false, "CopilotExtensions.AgentDispatch.Snapshot.$hash")
    }
    $held = $false
    try {
        $held = $mutex.WaitOne([TimeSpan]::FromSeconds($TimeoutSeconds))
    } catch [Threading.AbandonedMutexException] {
        $held = $true
    }
    if (-not $held) { $mutex.Dispose(); throw 'Timed out waiting for the agent-dispatch snapshot lock.' }
    return $mutex
}

function Materialize-DispatchSnapshot {
    param([string]$SnapshotDir, [string]$PluginDir)
    if ((Test-Path -LiteralPath (Join-Path $PluginDir 'packaged-assets.json')) -and
        -not (Test-Path -LiteralPath (Join-Path $PluginDir 'scripts\installer-engine.ps1'))) {
        $canonicalRoot = [IO.Path]::GetFullPath((Join-Path $PluginDir '..\..'))
        $materializer = Join-Path $canonicalRoot 'tools\materialize_launch_wrapper_assets.py'
        if (-not (Test-Path -LiteralPath $materializer -PathType Leaf)) {
            throw 'Raw Dispatch source requires its canonical packaged-assets materializer'
        }
        $python = Get-BootstrapPython
        if (-not $python) { throw 'Dispatch source materialization requires prepared bootstrap Python' }
        $diagnostic = ''
        $result = Invoke-Hidden -FilePath $python -ArgList @(
            '-I', '-B', $materializer, '--source-consumer', $PluginDir,
            '--destination-consumer', $SnapshotDir, '--canonical-root', $canonicalRoot
        ) -ErrorOutput ([ref]$diagnostic)
        if ($LASTEXITCODE -ne 0) {
            throw "Dispatch packaged-assets materialization failed: $result$diagnostic"
        }
    }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $libraries = [ordered]@{
        'agent-configuration-layers' = 'configuration-layers'
        'agent-update-driver' = 'update-driver'
        'agent-zdd' = 'zdd'
        'agent-procutil' = 'agent-procutil'
        'agent-dropin-registry' = 'dropin-registry'
        'agent-plugin-resolve' = 'plugin-resolve'
        'agent-single-instance-lease' = 'single-instance-lease'
        'agent-worktree-identity' = 'worktree-identity'
        'agent-process-telemetry' = 'process-telemetry'
        'agent-plugin-activation' = 'plugin-activation'
        'agent-repository-policy' = 'repository-policy'
        'agent-cli-core' = 'cli-core'
        'agent-killswitch' = 'killswitch'
    }
    $libsDir = Join-Path $SnapshotDir 'libs'
    New-Item -ItemType Directory -Path $libsDir -Force | Out-Null
    $project = Join-Path $SnapshotDir 'pyproject.toml'
    $text = [IO.File]::ReadAllText($project)
    foreach ($entry in $libraries.GetEnumerator()) {
        $destination = Join-Path $libsDir $entry.Value
        if (-not (Test-Path -LiteralPath (Join-Path $destination 'pyproject.toml'))) {
            $source = Resolve-VendoredLib -LibName $entry.Value -LibRoot $PluginDir
            if (-not $source) { throw "Cannot locate required snapshot library: $($entry.Value)" }
            Copy-Item -LiteralPath $source -Destination $destination -Recurse -Force
        }
        $old = '{0} = {{ path = "../../libs/{1}", editable = true }}' -f $entry.Key, $entry.Value
        $new = '{0} = {{ path = "libs/{1}" }}' -f $entry.Key, $entry.Value
        $text = $text.Replace($old, $new)
        $nested = Join-Path $destination 'pyproject.toml'
        [IO.File]::WriteAllText($nested, [IO.File]::ReadAllText($nested).Replace(', editable = true }', ' }'), $utf8)
    }
    [IO.File]::WriteAllText($project, $text, $utf8)
    foreach ($ext in @('ps1', 'sh')) {
        $name = "installer-engine.$ext"
        $source = Join-Path (Join-Path $PluginDir 'scripts') $name
        if (-not (Test-Path -LiteralPath $source)) {
            $source = Join-Path (Join-Path $PluginDir '..\..\libs\installer-engine') $name
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path (Join-Path $SnapshotDir 'scripts') $name) -Force
    }
    $sh = Join-Path $SnapshotDir 'scripts\install.sh'
    [IO.File]::WriteAllText($sh, [IO.File]::ReadAllText($sh).Replace(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"',
        '. "$SCRIPT_DIR/installer-engine.sh"'), $utf8)
    $ps1 = Join-Path $SnapshotDir 'scripts\install.ps1'
    [IO.File]::WriteAllText($ps1, [IO.File]::ReadAllText($ps1).Replace(
        '. (Join-Path $PSScriptRoot ''..\..\..\libs\installer-engine\installer-engine.ps1'')',
        '. (Join-Path $PSScriptRoot ''installer-engine.ps1'')'), $utf8)
}

function Get-DispatchSnapshotHash {
    param([string]$SnapshotDir)
    $root = [IO.Path]::GetFullPath($SnapshotDir).TrimEnd('/\') + [IO.Path]::DirectorySeparatorChar
    $entries = New-Object 'Collections.Generic.Dictionary[string,string]' ([StringComparer]::Ordinal)
    foreach ($item in Get-ChildItem -LiteralPath $SnapshotDir -Recurse -Force) {
        $relative = $item.FullName.Substring($root.Length).Replace('\', '/')
        $entries[$relative] = if ($item.PSIsContainer) { 'D' } else { 'F' + (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash }
    }
    $names = [string[]]@($entries.Keys)
    [Array]::Sort($names, [StringComparer]::Ordinal)
    $records = foreach ($name in $names) { "$($name.Length):$name$($entries[$name])" }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes(
            [string]::Join("`n", [string[]]@($records))
        ))).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function New-PluginBuildSnapshot {
    <# Copy $PluginDir into a durable, version-pinned snapshot under
       $InstallDir/snapshots/<ver>/ and return that path -- so every build
       subprocess this installer spawns (uv's PEP 517 build backend included)
       sets ITS OWN cwd inside a folder `copilot plugin update` never touches.
       An update only ever deletes/replaces the live, swappable marketplace
       payload (~/.copilot/installed-plugins/.../agent-dispatch); a snapshot
       under $InstallDir is immutable once written and is removed only once
       nothing references it. Build subprocesses must not hold the swappable
       payload open and block an update with ERROR_SHARING_VIOLATION.

       Existing snapshots are reused without a copy-of-a-copy. Direct local
       builds with canonical packaged assets use the same materialized,
       content-addressed snapshots as local stamps, without editing the checkout.
       -ForStamp materializes a local checkout's dependencies into a
       content-addressed standalone snapshot too. Identical material reuses
       its snapshot; source, engine or library edits publish a new identity.

       -BestEffort (Install-Runtime's own call site): on a copy failure
       (disk full, permissions) logs a warning and returns $PluginDir
       unchanged -- an acceptable degraded outcome, since the only
       consequence is building from the live payload again rather than
       aborting the whole install. Raw source with canonical packaged assets
       must fail instead: an unmaterialized fallback cannot build a complete
       application wheel. Without -BestEffort (Invoke-Stamp's call
       site): a copy failure THROWS instead. Invoke-Stamp persists this
       function's return value as the self-provisioning binstub's durable
       `payload-dir`/`stamped-version` marker and reports success
       regardless of what it received back -- a swallowed failure there
       would silently publish a marker pointing at the wrong (transient,
       or merely unchanged) directory while claiming the stamp succeeded,
       instead of failing it outright. A missing source version always
       degrades (no version to snapshot under), regardless of -BestEffort. #>
    param(
        [Parameter(Mandatory)][string]$PluginDir,
        [Parameter(Mandatory)][string]$InstallDir,
        [string]$Version,
        [switch]$BestEffort,
        [switch]$ForStamp
    )
    if (Test-Path -LiteralPath (Join-Path $PluginDir 'runtime-source.json')) {
        return (Publish-SourceSnapshot)
    }
    $rawAssets = (Test-Path -LiteralPath (Join-Path $PluginDir 'packaged-assets.json')) -and
        -not (Test-Path -LiteralPath (Join-Path $PluginDir 'scripts\installer-engine.ps1'))
    $localStamp = ($ForStamp -or $rawAssets) -and ((Get-SourceKind -PluginPath $PluginDir) -ne 'marketplace')
    if (-not $ForStamp -and -not $rawAssets -and (Get-SourceKind -PluginPath $PluginDir) -ne 'marketplace') {
        return $PluginDir
    }
    # Containment root is $InstallDir/snapshots specifically, NOT $InstallDir
    # itself -- $InstallDir also hosts the self-stage area
    # ($InstallDir/.install-stage/<ts>-<pid>/, see the self-stage relocation
    # near the top of this script) that a normal marketplace stamp/install
    # run commonly passes as $PluginDir. That stage is exactly as transient
    # as the marketplace payload this function exists to avoid -- treating
    # it as already-safe would skip snapshot creation entirely and leave
    # Invoke-Stamp publishing a payload-dir marker that a later installer
    # invocation reaps once its owner PID exits.
    $snapshotsRoot = Join-Path $InstallDir 'snapshots'
    $installRoot = Resolve-Path -LiteralPath $snapshotsRoot -ErrorAction SilentlyContinue
    if ($installRoot) {
        # Platform-portable, non-wildcard containment check: this script
        # also runs under pwsh on Linux/macOS, where a hardcoded '\' never
        # matches and a case-sensitive filesystem makes case-insensitive
        # comparison wrong -- compare with the real separator and the
        # platform's own case sensitivity, as a literal prefix (no `-like`
        # globbing, which would mis-match a path containing '[', ']', or '*').
        # $IsWindows is undefined under Windows PowerShell 5.1 (this script
        # is PS5+ compatible, see its own synopsis) and would throw under
        # Set-StrictMode -- use the script's existing PS5-safe OS check.
        $sep = [IO.Path]::DirectorySeparatorChar
        $prefix = $installRoot.Path.TrimEnd('/\') + $sep
        $pluginNorm = $PluginDir.TrimEnd('/\') + $sep
        $cmp = if ($env:OS -eq 'Windows_NT') { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
        if ($pluginNorm.StartsWith($prefix, $cmp)) {
            return $PluginDir
        }
    }
    if (-not $Version) {
        if ($rawAssets) { throw 'Raw Dispatch source requires a version for packaged-assets preparation' }
        Write-Skip 'No source version resolved -- building from the live payload (snapshot skipped)'
        return $PluginDir
    }
    # Lock-free fast path, BEFORE acquiring any mutex: a published snapshot is
    # immutable (see the rename-aside/immutable-publish comment below), so
    # reading it needs no lock at all -- exactly how the binstub's own
    # first-use read already works. Without this check up front, a `stamp`
    # invocation (this function's only other caller besides Install-Runtime)
    # would queue behind Install-Runtime's OWN acquisition of this identical
    # version-scoped mutex -- which Install-Runtime can hold for its full
    # 30-120+ second package build, not just this function's short
    # check/copy/publish sequence -- and time out on this function's much
    # shorter default lock timeout even though the snapshot it actually
    # needs is already valid and sitting on disk. Checked again, inside the
    # lock, below: a concurrent publisher could still be mid-build right
    # now, so this early check is a (correct, since immutable) optimization,
    # never a substitute for the authoritative check.
    $snapDirFast = Join-Path (Join-Path $InstallDir 'snapshots') $Version
    if (-not $localStamp -and (Test-Path (Join-Path $snapDirFast 'pyproject.toml'))) {
        Write-Ok "Reusing existing build snapshot: $snapDirFast"
        return $snapDirFast
    }
    try {
        # Initialized before any failure-prone step (mutex acquisition
        # included) so the outer catch below can safely check it under this
        # script's Set-StrictMode without an "uninitialized variable" error
        # when a failure happens before $snapTmp is ever assigned.
        $snapTmp = $null
        # Serialize the whole check/copy/publish sequence below against a
        # concurrent caller racing the same $InstallDir (see
        # Enter-PluginSnapshotLock's own docstring for the exact race this
        # closes). A lock-acquisition timeout flows through this same catch,
        # so -BestEffort still governs whether that degrades gracefully.
        $snapMutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -Version $Version
        try {
            if (-not (Test-Path $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }
            $snapDir = Join-Path (Join-Path $InstallDir 'snapshots') $Version
            # Same-version idempotent fast path (mirrors agent-machines'
            # scripts/init.ps1 stamp mutex): a snapshot for this EXACT version
            # that already looks valid would be rebuilt byte-identical anyway,
            # so skip the whole copy -- also closes the replacement race below
            # for the common case (nothing to publish means nothing to race).
            $snapValid = Test-Path (Join-Path $snapDir 'pyproject.toml')
            if (-not $localStamp -and $snapValid) {
                Write-Ok "Reusing existing build snapshot: $snapDir"
                return $snapDir
            }
            $snapTmp = "$snapDir.tmp-$PID"
            if (Test-Path $snapTmp) { Remove-Item $snapTmp -Recurse -Force -ErrorAction SilentlyContinue }
            New-Item -ItemType Directory -Path $snapTmp -Force | Out-Null
            # Copy everything needed to `uv pip install .` (src, libs, scripts,
            # pyproject, plugin.json, hooks, README); skip VCS/build/test junk --
            # same exclusion list Invoke-Stamp uses for its own snapshot.
            $exclude = @('.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist', '.pytest_cache', '.mypy_cache', 'tests')
            Get-ChildItem -LiteralPath $PluginDir -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
                Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $snapTmp $_.Name) -Recurse -Force
            }
            Materialize-DispatchSnapshot -SnapshotDir $snapTmp -PluginDir $PluginDir
            if ($localStamp) {
                $snapDir = Join-Path $snapshotsRoot "$Version-$(Get-DispatchSnapshotHash -SnapshotDir $snapTmp)"
                if (Test-Path -LiteralPath (Join-Path $snapDir 'pyproject.toml')) {
                    Remove-Item -LiteralPath $snapTmp -Recurse -Force -ErrorAction Stop
                    $snapTmp = $null
                    Publish-FileAtomically -Path (Join-Path $InstallDir "stamp-candidate-$Version") -Content $snapDir -Encoding (New-Object Text.UTF8Encoding($false))
                    Write-Ok "Reusing content-addressed build snapshot: $snapDir"
                    return $snapDir
                }
            }
            # A published snapshot is immutable: Invoke-Stamp's payload-dir
            # marker, and this function's own return value, can be read by a
            # CONCURRENT first-use binstub invocation outside this mutex (the
            # binstub is a reader, never a publisher, so it never takes this
            # lock). Deleting $snapDir before moving the replacement in would
            # leave NO snapshot at all for the entire remainder of this copy
            # -- a race reading that window sees a missing directory, not
            # merely a stale one. Rename the old copy aside first (a
            # directory rename is metadata-only, so the window where
            # $snapDir doesn't exist shrinks to the Move-Item's own atomic
            # rename) rather than deleting the still-advertised snapshot
            # outright.
            if (Test-Path $snapDir) {
                $snapStale = "$snapDir.stale-$PID"
                # Terminating (no -ErrorAction SilentlyContinue): if this
                # rename fails (e.g. Windows still has $snapDir open), letting
                # execution continue to Move-Item below would find $snapDir
                # STILL present -- PowerShell then treats it as a destination
                # CONTAINER and moves $snapTmp INSIDE it instead of replacing
                # it, silently returning a root that lacks pyproject.toml at
                # the expected path. Let this throw into the outer catch,
                # which cleans up $snapTmp and -- on the -BestEffort path --
                # correctly degrades to the live payload instead.
                Rename-Item -LiteralPath $snapDir -NewName (Split-Path -Leaf $snapStale)
            }
            Move-Item -LiteralPath $snapTmp -Destination $snapDir -Force
            if ($localStamp) {
                Publish-FileAtomically -Path (Join-Path $InstallDir "stamp-candidate-$Version") -Content $snapDir -Encoding (New-Object Text.UTF8Encoding($false))
            }
            Get-ChildItem -LiteralPath (Split-Path -Parent $snapDir) -Directory -Filter "$(Split-Path -Leaf $snapDir).stale-*" -ErrorAction SilentlyContinue |
                ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
            Write-Ok "Building from durable snapshot: $snapDir (never locks the marketplace payload)"
            return $snapDir
        } finally {
            [void]$snapMutex.ReleaseMutex()
            $snapMutex.Dispose()
        }
    } catch {
        # A failure mid-copy/move (disk full, permissions) can leave this
        # attempt's own $snapTmp behind. Every attempt uses a fresh PID
        # suffix, so on the -BestEffort path (which swallows this and lets
        # the caller retry on its next invocation) nothing else would ever
        # remove it -- a repeatedly-failing degrade would accumulate a
        # distinct, never-reaped partial tree on every single attempt.
        if ($snapTmp -and (Test-Path $snapTmp)) {
            Remove-Item -LiteralPath $snapTmp -Recurse -Force -ErrorAction SilentlyContinue
        }
        if (-not $BestEffort -or $rawAssets) { throw }
        Write-Warn "Could not create build snapshot ($($_.Exception.Message)) -- building from the live payload"
        return $PluginDir
    }
}

function Get-DispatchRegistryPathKey([string]$Path) {
    if (-not $Path -or $Path -match '[\r\n]' -or $Path -match '(^|[\\/])\.\.([\\/]|$)') { return }
    if ($Path -notmatch '^(?:/|[A-Za-z]:[\\/]|\\\\[^\\])') { return }
    try { $full = [IO.Path]::GetFullPath($Path) } catch { return }
    return $full.TrimEnd([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar)
}

function Get-DispatchOrdinaryEntry([string]$Path) {
    try { $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop }
    catch [System.Management.Automation.ItemNotFoundException] { return }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Worktrees footprint contains a redirected path'
    }
    return $item
}

function Get-DispatchWorktreesFootprint([string]$Suite) {
    $suiteItem = Get-DispatchOrdinaryEntry $Suite
    if ($suiteItem -and -not $suiteItem.PSIsContainer) { return }
    $selector = Get-DispatchOrdinaryEntry (Join-Path $Suite 'install-footprint')
    if (-not $selector) { return 'legacy' }
    if ($selector.PSIsContainer -or $selector.Length -gt 8) { return }
    $stream = [IO.File]::OpenRead($selector.FullName)
    try {
        $buffer = New-Object byte[] 9
        $count = 0
        while ($count -lt $buffer.Length) {
            $read = $stream.Read($buffer, $count, $buffer.Length - $count)
            if (-not $read) { break }
            $count += $read
        }
        $marker = [Text.Encoding]::ASCII.GetString($buffer, 0, $count)
    } finally { $stream.Dispose() }
    foreach ($word in @('new', 'legacy')) {
        foreach ($candidate in @($word, "$word`n", "$word`r`n")) {
            if ([string]::Equals($marker, $candidate, [StringComparison]::Ordinal)) { return $word }
        }
    }
}

function Get-DispatchWorktreesProfile {
    return (Get-DispatchRegistryPathKey $(if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }))
}

function Get-DispatchSelectedWorktreesRegistry {
    if ($env:AGENT_WORKTREES_PROJECTS_YAML) { return $env:AGENT_WORKTREES_PROJECTS_YAML }
    if ($env:AGENT_WORKTREES_HOME) { return (Join-Path $env:AGENT_WORKTREES_HOME 'projects.yaml') }
    if ($env:COPILOT_EXTENSIONS_CONTEXT -or $env:COPILOT_EXTENSIONS_INSTALL_CONTEXT) { return }
    $profileDir = Get-DispatchWorktreesProfile
    $registryHome = Get-DispatchRegistryPathKey $(if ($env:AGENT_HOME) { $env:AGENT_HOME } else { $profileDir })
    if (-not $registryHome -or -not [IO.Directory]::Exists($registryHome)) { return }
    $suite = Join-Path $registryHome '.copilot-extensions'
    $root = Get-DispatchRegistryPathKey $InstallDir
    try {
        if ($InstallDir -and -not $root) { return }
        $selected = $null
        if ($root -match '^(.*)[\\/]apps[\\/]agent-dispatch$') {
            $appSuite = $Matches[1]
            $defaultSuite = Join-Path $profileDir '.copilot-extensions'
            if ($appSuite -eq $defaultSuite -and
                    (Get-DispatchWorktreesFootprint $defaultSuite) -ne 'new') {
                return
            }
            if ($registryHome -eq $profileDir -or $appSuite -eq $defaultSuite) {
                $suite = $appSuite
                $selected = 'new'
            }
        }
        if (-not $selected) {
            $selected = Get-DispatchWorktreesFootprint $suite
            if (-not $selected) { return }
        }
        if ($selected -eq 'new') {
            $suiteItem = Get-DispatchOrdinaryEntry $suite
            if ($suiteItem -and -not $suiteItem.PSIsContainer) { return }
            $registryDir = Join-Path $suite 'registry'
        } else { $registryDir = Join-Path $registryHome '.agent-worktrees' }
        $dir = Get-DispatchOrdinaryEntry $registryDir
        if ($dir -and -not $dir.PSIsContainer) { return }
        $registry = Join-Path $registryDir 'projects.yaml'
        $file = Get-DispatchOrdinaryEntry $registry
        if ($file -and $file.PSIsContainer) { return }
        return $registry
    } catch { return }
}

function Get-AdoptedProjects([string]$Registry) {
    if (-not $Registry) { $Registry = Get-DispatchSelectedWorktreesRegistry }
    if (-not $Registry -or -not [IO.File]::Exists($Registry)) { return }
    $names = @()
    $inProjects = $false
    try { $lines = [IO.File]::ReadAllLines($Registry) } catch { return }
    foreach ($line in $lines) {
        if ($line -match '^projects:\s*$') { $inProjects = $true; continue }
        if ($line -match '^[^\s#]') { $inProjects = $false }
        if ($inProjects -and $line -match '^  ([A-Za-z0-9._-]+):\s*$') {
            $names += $Matches[1]
        }
    }
    return $names
}

function Invoke-DispatchWorktreesMachineQuery([string]$Python, [string[]]$ProjectArgs) {
    try {
        $output = @(& $Python -IB -m agent_worktrees @ProjectArgs get machine 2>$null)
        if ($LASTEXITCODE -eq 0 -and $output.Count) { return $output[0] }
    } catch { return }
}

function Get-DispatchWorktreesMachine {
    if ($env:COPILOT_EXTENSIONS_CONTEXT -or $env:COPILOT_EXTENSIONS_INSTALL_CONTEXT) { return }
    $selected = Get-DispatchSelectedWorktreesRegistry
    $registry = Get-DispatchRegistryPathKey $selected
    if (-not $registry) { return }
    $peerHome = $env:AGENT_HOME
    $app = $false
    try {
        $null = Get-DispatchOrdinaryEntry $registry
        $null = Get-DispatchOrdinaryEntry (Split-Path -Parent $registry)
        $profileDir = Get-DispatchWorktreesProfile
        if (-not $profileDir) { return }
        if ($registry -match '^(.*)[\\/]\.agent-worktrees[\\/]projects\.yaml$') {
            $peerHome = $Matches[1]
            $root = Join-Path $profileDir '.agent-worktrees' # footprint-path: allow legacy-fallback
        } elseif ($registry -match '^(.*)[\\/]registry[\\/]projects\.yaml$') {
            $app = $true
            $suite = $Matches[1]
            $profileSuite = Join-Path $profileDir '.copilot-extensions'
            if ((Get-DispatchWorktreesFootprint $profileSuite) -ne 'new') { return }
            $apps = Join-Path $suite 'apps'
            $null = Get-DispatchOrdinaryEntry $suite
            $null = Get-DispatchOrdinaryEntry $apps
            $root = Join-Path $apps 'agent-worktrees'
        } else { return }
        $null = Get-DispatchOrdinaryEntry $root
        $bin = Join-Path $root 'bin'
        $null = Get-DispatchOrdinaryEntry $bin
        $resolver = Get-DispatchOrdinaryEntry (Join-Path $bin 'resolve-runtime.ps1')
        if (-not $resolver -or $resolver.PSIsContainer) { return }
        $priorRoot, $priorFollow, $priorHome = $env:AGENT_RT_ROOT, $env:AGENT_RT_FOLLOW, $env:AGENT_HOME
        $priorProfile = $env:USERPROFILE
        try {
            $env:AGENT_RT_ROOT = $root
            $env:AGENT_RT_FOLLOW = '1'
            $env:USERPROFILE = $profileDir
            . $resolver.FullName -TraceMode read-only # marketplace-isolation: allow installer-management
            if ($AwFenced -or -not $AwPy) { return }
            $versionsRoot = (Join-Path $root 'versions') + [IO.Path]::DirectorySeparatorChar
            $python = Get-DispatchRegistryPathKey $AwPy
            if (-not $python -or -not $python.StartsWith($versionsRoot, [StringComparison]::OrdinalIgnoreCase)) { return }
            $parts = $python.Substring($versionsRoot.Length) -split '[\\/]'
            $slot = Join-Path $versionsRoot $parts[0]
            $null = Get-DispatchOrdinaryEntry $versionsRoot
            $null = Get-DispatchOrdinaryEntry $slot
            if ($app) {
                if ($parts.Length -ne 4 -or $parts[1] -cne '.venv') { return }
                $binding = Get-DispatchOrdinaryEntry (Join-Path $slot 'application.json')
                if (-not $binding -or $binding.PSIsContainer) { return }
                $null = Get-DispatchOrdinaryEntry (Join-Path $slot '.venv')
            }
            $null = Get-DispatchOrdinaryEntry (Split-Path -Parent $python)
            $env:AGENT_HOME = $peerHome
            $machine = Invoke-DispatchWorktreesMachineQuery $python
            if (-not $machine) {
                foreach ($project in (Get-AdoptedProjects $registry)) {
                    $machine = Invoke-DispatchWorktreesMachineQuery $python @('--project', $project)
                    if ($machine) { break }
                }
            }
        } finally {
            $env:USERPROFILE = $priorProfile
            $env:AGENT_HOME = $priorHome
            $env:AGENT_RT_ROOT = $priorRoot
            $env:AGENT_RT_FOLLOW = $priorFollow
        }
        if ($app -and (Get-DispatchWorktreesFootprint $profileSuite) -ne 'new') { return }
        if ($machine -and $selected -ceq (Get-DispatchSelectedWorktreesRegistry)) { return $machine }
    } catch { return }
}

function Deploy-SelfProvisioningBinstub {
    <# Deploy the agent-dispatch CLI binstubs into ~/.local/bin, SELF-PROVISIONING
       (#1393): fast-path the built versioned slot's python; if no slot is built
       yet (a `stamp` deferred the venv), provision on first use. The primary
       first-use path fetches and runs the UPSTREAM installer via the STABLE
       public-install-surface proxy (install/dispatch/bootstrap.ps1 on
       `main`, which itself resolves to the current real
       services/dispatch/bootstrap.ps1 -- see
       docs/patterns/standalone-service-layout.md) rather than relying
       on the plugin's own already-staged payload -- this is the transition
       toward a single installer source of truth (agent-dispatch-standalone-
       container effort, Phase 4). The locally stamped snapshot's
       `scripts/install.ps1 provision` remains a fallback for offline/network-
       restricted hosts (set AGENT_DISPATCH_PROVISION_OFFLINE=1 to skip the
       network attempt and go straight to it); it is expected to be dropped
       once the on-demand fetch path is validated. Opt out of provisioning
       entirely with AGENT_DISPATCH_NO_SELFPROVISION=1.

       Primary agent-dispatch.ps1 (ExternalScript, resolved ahead of the .cmd in
       the same dir; forwards argv verbatim via @args) + agent-dispatch.cmd
       fallback for non-PowerShell callers. Both launch the signed venv python via
       -m, never the SAC-blocked console-script trampoline .exe. #>
    Assert-SourceRuntime
    if (Get-Variable -Name SourceRuntimeIdentity -Scope Script -ValueOnly -ErrorAction SilentlyContinue) {
        $snapshot = Publish-SourceSnapshot
        Publish-SourceRedirects -Snapshot $snapshot
    }
    if (-not (Test-Path $LocalBin)) {
        New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $machine = $env:AGENT_DISPATCH_SUPERVISE_MACHINE
    if (-not $machine) { $machine = Get-DispatchWorktreesMachine }
    if (-not $machine) { $machine = [Environment]::MachineName.ToLowerInvariant() }
    if ($machine) {
        [System.IO.File]::WriteAllText(
            (Join-Path $InstallDir 'machine'),
            $machine.Trim().ToLowerInvariant(),
            $utf8NoBom
        )
    }

    # Co-deploy the canonical resolvers so every launcher resolves identically
    # (uniform-runtime-resolution, #765).
    $binDir = Join-Path $InstallDir 'bin'
    if (-not (Test-Path $binDir)) { New-Item -ItemType Directory -Path $binDir -Force | Out-Null }
    foreach ($r in @('resolve-runtime.ps1', 'resolve-runtime.sh', 'runtime-gate.ps1', 'runtime-gate.sh', 'bootstrap-python.sh',
            'delegated-waiter-callback.ps1', 'delegated-waiter-callback.sh',
            'bootstrap-python-version.txt', 'bootstrap-python-launcher.txt')) {
        $rSrc = Join-Path $PSScriptRoot $r
        if (Test-Path $rSrc) { Copy-Item $rSrc (Join-Path $binDir $r) -Force }
    }
    $bootstrapSource = Join-Path $PSScriptRoot '_bootstrap_python'
    if (Test-Path -LiteralPath $bootstrapSource -PathType Container) {
        $bootstrapDestination = Join-Path $binDir '_bootstrap_python'
        [void][IO.Directory]::CreateDirectory($bootstrapDestination)
        foreach ($support in Get-ChildItem -LiteralPath $bootstrapSource -File) {
            Copy-Item -LiteralPath $support.FullName -Destination (Join-Path $bootstrapDestination $support.Name) -Force
        }
    }
    $contextDir = Join-Path $binDir 'installation-context'
    [void][IO.Directory]::CreateDirectory($contextDir)
    foreach ($support in Get-ChildItem -LiteralPath (Join-Path $PSScriptRoot 'installation-context') -File) {
        Copy-Item -LiteralPath $support.FullName -Destination (Join-Path $contextDir $support.Name) -Force
    }

    if (-not (Test-Path -LiteralPath $legacyInstallDir -PathType Container) -or
        (Get-InstallDirectoryIdentity -Path $InstallDir) -cne
            (Get-InstallDirectoryIdentity -Path $legacyInstallDir)) {
        Write-Ok 'Scoped install keeps the global compatibility binstubs unchanged'
        return
    }

    $ps1Path = Join-Path $LocalBin 'agent-dispatch.ps1'
    $ps1Content = @'
$env:PYTHONUTF8 = '1'
$env:AGENT_DISPATCH_COMMAND_MODULE = 'agent_dispatch'
$env:AGENT_DISPATCH_PAYLOAD_ROOT = '@PAYLOAD_ROOT@'
& (Join-Path '@INSTALL_DIR@' 'bin\runtime-gate.ps1') @args
exit $LASTEXITCODE
'@
    $ps1Content = $ps1Content.Replace('@INSTALL_DIR@', $InstallDir.Replace("'", "''"))
    $publisher = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
    $ps1Content = $ps1Content.Replace('@PAYLOAD_ROOT@', $publisher.Replace("'", "''"))
    [System.IO.File]::WriteAllText($ps1Path, $ps1Content, $utf8NoBom)

    $stubPath = Join-Path $LocalBin 'agent-dispatch.cmd'
    # cmd fallback: delegate to the .ps1 binstub so resolution stays uniform with
    # the canonical resolve-runtime.ps1 chain and self-provisioning is shared.
    $stubContent = @'
@echo off
setlocal
set "PYTHONUTF8=1"
set "_PS1=%~dp0agent-dispatch.ps1"
if not exist "%_PS1%" (echo [agent-dispatch] binstub not found: %_PS1%>&2 & exit /b 127)
set "_PSHOST="
for /f "delims=" %%I in ('"%SystemRoot%\System32\where.exe" pwsh 2^>nul') do if not defined _PSHOST set "_PSHOST=%%I"
if not defined _PSHOST set "_PSHOST=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
"%_PSHOST%" -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*
exit /b %ERRORLEVEL%
'@
    [System.IO.File]::WriteAllText($stubPath, $stubContent, $utf8NoBom)
    $boardPs1Path = Join-Path $LocalBin 'agent-dispatch-board.ps1'
    [System.IO.File]::WriteAllText(
        $boardPs1Path,
        $ps1Content.Replace("AGENT_DISPATCH_COMMAND_MODULE = 'agent_dispatch'", "AGENT_DISPATCH_COMMAND_MODULE = 'agent_dispatch.board_cli'"),
        $utf8NoBom
    )
    $boardStubPath = Join-Path $LocalBin 'agent-dispatch-board.cmd'
    $boardStubContent = $stubContent.Replace('%~dp0agent-dispatch.ps1', '%~dp0agent-dispatch-board.ps1')
    [System.IO.File]::WriteAllText($boardStubPath, $boardStubContent, $utf8NoBom)
    Write-Ok "Binstub: $stubPath (self-provisioning)"
    Write-Ok "Fast board binstub: $boardStubPath"
}

function Test-DispatchVenv {
    param([string]$Dir, [string]$Python)
    if (-not (Test-Path -LiteralPath (Join-Path $Dir 'pyvenv.cfg') -PathType Leaf) -or
        -not (Test-Path -LiteralPath $Python -PathType Leaf)) { return $false }
    $result = Invoke-NativeCapture {
        & $Python -I -B -c 'import os, sys; print(os.path.normcase(os.path.abspath(sys.prefix))); print("1" if sys.prefix != sys.base_prefix else "0")'
    }
    $probe = @($result.Output -split '\r?\n')
    if ($result.ExitCode -ne 0 -or $probe.Count -lt 2 -or $probe[1].Trim() -ne '1') { return $false }
    $actual = [IO.Path]::GetFullPath($probe[0].Trim()).TrimEnd('\', '/')
    $expected = [IO.Path]::GetFullPath($Dir).TrimEnd('\', '/')
    $comparison = if ($env:OS -eq 'Windows_NT') { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
    return [string]::Equals($actual, $expected, $comparison)
}

function Install-RetainedRuntime {
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $VenvPython -I -B -c 'import agent_dispatch, agent_dispatch.embody, agent_dispatch.__main__' 2>$null
    $slotOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevEAP
    if (-not $slotOk) { throw 'Retained runtime failed its health gate; not activating' }
    $mutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -TimeoutSeconds $script:GlobalActivationLockTimeoutSeconds
    try {
        if (-not (Invoke-VersionedActivate)) { throw 'Retained runtime activation failed' }
        if (Test-ActivationSupersededNow) { throw 'Retained runtime activation was superseded' }
        Assert-DispatchActions @('runtime-activation')
        Deploy-SelfProvisioningBinstub
        Write-Manifest
    } finally {
        [void]$mutex.ReleaseMutex()
        $mutex.Dispose()
    }
}

function New-DispatchRuntimeVenv {
    param([Parameter(Mandatory)][string]$UvCommand, [string]$BasePython)
    $bootstrap = Join-Path (Split-Path -Parent $script:InstallerDependencyPolicy) 'bootstrap-uv.ps1'
    if (-not (Test-Path -LiteralPath $bootstrap -PathType Leaf)) {
        throw 'Managed runtime construction requires the selected installer bootstrap assets'
    }
    . $bootstrap
    $selectedUvCommand = $UvCommand
    $childEnvironment = Get-UvBootstrapEnvironment
    $childEnvironment.UV_CONFIG_FILE = $null
    $childEnvironment.UV_NO_CONFIG = '1'
    function Invoke-DispatchRuntimeUv {
        param([Parameter(ValueFromRemainingArguments)][string[]]$UvArguments)
        $diagnostic = ''
        $output = Invoke-Hidden -FilePath $selectedUvCommand -ArgList $UvArguments `
            -Environment $childEnvironment -ErrorOutput ([ref]$diagnostic)
        $code = $LASTEXITCODE
        if ($output) { $output }
        if ($diagnostic) { $diagnostic }
        $global:LASTEXITCODE = $code
    }
    # A bare 3.12 request records uv's minor-version junction as the venv home.
    # Windows RedirectionGuard refuses that junction in SSH/network logons
    # (os error 448), so the runtime would only start interactively. Pin the
    # installed exact managed patch so the venv home is a real directory.
    $pythonRequest = '3.12'
    $exact = $null
    $signedBase = $BasePython
    if (-not $signedBase) {
        $exact = Resolve-UvManagedPatchVersion -PythonVersion $pythonRequest -UvCommand Invoke-DispatchRuntimeUv
        if ($exact) { $pythonRequest = $exact }
        $signedBase = Get-InstallerManagedSignedBasePython -UvCommand Invoke-DispatchRuntimeUv -PythonVersion $pythonRequest
    }
    if ($signedBase) {
        $diagnostic = ''
        $output = Invoke-Hidden -FilePath $signedBase `
            -ArgList @('-I', '-B', '-m', 'venv', '--copies', $VenvDir) `
            -ErrorOutput ([ref]$diagnostic)
        $code = $LASTEXITCODE
        if (-not (Test-DispatchVenv -Dir $VenvDir -Python $VenvPython)) {
            throw "Selected Python venv failed validation (exit $code): $output$diagnostic"
        }
        if ($code -ne 0) { Write-Warn "Selected Python exited $code after producing a usable venv" }
        return
    }
    # The versioned construction owner retains partial-slot cleanup and receipts.
    $uvArguments = @('--python', $pythonRequest, '--managed-python', '--no-project', '--allow-existing')
    $result = Invoke-UvVenvResilient -VenvDir $VenvDir -UvCommand Invoke-DispatchRuntimeUv `
        -Arguments $uvArguments
    if ($exact) {
        # Already pinned; neither fallback below applies.
    } elseif ($result.ExitCode -eq 0) {
        # uv may have just installed 3.12 for this request; re-home the new venv
        # onto that exact patch instead of the minor-version junction.
        $exact = Resolve-UvManagedPatchVersion -PythonVersion '3.12' -UvCommand Invoke-DispatchRuntimeUv
        if ($exact) {
            $uvArguments[1] = $exact
            $result = Invoke-UvVenvResilient -VenvDir $VenvDir -UvCommand Invoke-DispatchRuntimeUv `
                -Arguments $uvArguments
        }
    } elseif (Test-IsUntrustedMountPointRefusal ($result.Output | Out-String)) {
        # Windows RedirectionGuard (e.g. Microsoft Dev Box) refuses uv's minor
        # junction; retry once with the installed exact managed 3.12 patch.
        $exact = Resolve-UvManagedPatchVersion -PythonVersion '3.12' -UvCommand Invoke-DispatchRuntimeUv
        if ($exact) {
            Write-Warn "uv refused the managed Python 3.12 link (os error 448) -- retrying with the installed $exact interpreter"
            $uvArguments[1] = $exact
            $result = Invoke-UvVenvResilient -VenvDir $VenvDir -UvCommand Invoke-DispatchRuntimeUv `
                -Arguments $uvArguments
        }
    }
    if ($result.ExitCode -ne 0 -or -not (Test-DispatchVenv -Dir $VenvDir -Python $VenvPython)) {
        throw "Managed Python 3.12 venv failed validation (exit $($result.ExitCode)): $($result.Output)"
    }
}

function Install-Runtime {
    param([switch]$PrepareOnly)
    if ($PrepareOnly -and -not $VersionedRuntime) {
        throw 'Preparation requires a versioned runtime candidate'
    }
    if (Get-Variable PreserveSupervisors -ValueOnly -ErrorAction SilentlyContinue) {
        $legacyVenv = Join-Path $InstallDir '.venv'
        try {
            [IO.File]::GetAttributes($legacyVenv) | Out-Null
            throw 'Supervisor preservation requires an installation without a legacy .venv path'
        } catch [IO.FileNotFoundException] {
        } catch [IO.DirectoryNotFoundException] {
        }
    }
    if ($RetainedRuntime) { Install-RetainedRuntime; return }
    Assert-SourceRuntime
    $selectedBasePython = if ($WheelProfile) { $WheelPython } else { Resolve-DispatchBasePython }
    if (-not (Test-Path $PkgSrcDir)) {
        Write-Fail "Package source not found at $PkgSrcDir"
        exit 1
    }

    # Build from a durable, version-pinned snapshot -- never from the live,
    # swappable marketplace payload ($PluginDir) -- so a uv/setuptools build
    # subprocess's own cwd can never block `copilot plugin update`. See
    # New-PluginBuildSnapshot's docstring for the confirmed incident.
    # -BestEffort: a failed snapshot here only means building from the live
    # payload again (the prior, only-ever behavior) -- not fatal.
    #
    # The OUTER lock below (same $InstallDir + $SrcVersion key
    # New-PluginBuildSnapshot's own inner acquisition reenters harmlessly)
    # spans snapshot resolution through the end of the actual package
    # install: two same-version callers both taking the snapshot-reuse fast
    # path would otherwise concurrently scrub/rebuild PEP 517 artifacts
    # (build/, *.egg-info) under the SAME shared $BuildSrcDir, each able to
    # delete the other's in-progress build output. Scoped BY VERSION (not
    # just $InstallDir): a wedged build backend for one version must never
    # block an unrelated, newer-version install's own independent lock. A
    # real build can run ~30-120s on its own (see
    # Deploy-SelfProvisioningBinstub's own first-use estimate), so this
    # acquisition passes a much longer timeout than the short snapshot-only
    # default -- `exit` (used throughout the build steps below on failure)
    # still runs this `finally`, confirmed: PowerShell unwinds pending
    # `finally` blocks before an `exit` actually terminates the process.
    $buildMutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -Version $SrcVersion -TimeoutSeconds 180
    $originalDependencyPolicy = $script:InstallerDependencyPolicy
    try {
    Assert-SourceRuntime
    $BuildSrcDir = New-PluginBuildSnapshot -PluginDir $PluginDir -InstallDir $InstallDir -Version $SrcVersion -BestEffort
    if ($BuildSrcDir -ne $PluginDir) {
        # Attribute the copied sources through their own standalone helper,
        # not the original payload's unrelated source root.
        $script:InstallerDependencyPolicy = Join-Path $BuildSrcDir 'scripts\installer_dependency_policy.py'
        if (-not (Test-Path -LiteralPath $script:InstallerDependencyPolicy -PathType Leaf)) {
            throw "Build snapshot dependency policy is unavailable: $script:InstallerDependencyPolicy"
        }
    }

    $pythonCmd = $selectedBasePython
    if (-not $pythonCmd) { $pythonCmd = Get-BootstrapPython -ExternalOnly }
    if (-not $pythonCmd) {
        Write-Fail 'No usable Python 3.11+ for source/construction helpers'
        Write-Host '    Prepare the declared managed installer Python through its prerequisite setup owner.' -ForegroundColor DarkGray
        exit 1
    }
    Write-Ok "Python: $pythonCmd"

    $directories = if ($PrepareOnly) { @($InstallDir) } else { @($InstallDir, $LocalBin) }
    foreach ($dir in $directories) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    Write-Ok "Directories: $InstallDir"

    [void](Invoke-VersionedSlotClean)
    if ($selectedBasePython -and (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        Assert-DispatchCandidateBase -Python $VenvPython -BasePython $selectedBasePython
    }
    if (-not $script:RuntimeConstructionReuse) {
    $UvCommand = if ($WheelProfile) { $WheelUv } else { Ensure-Uv -InstallRoot $InstallDir }
    if (-not $UvCommand) {
        throw 'uv is required for Dispatch runtime construction and dependency installation'
    }
    if (-not (Test-DispatchVenv -Dir $VenvDir -Python $VenvPython)) {
        Write-Step 'Creating venv with the selected base or uv-managed Python 3.12...'
        New-DispatchRuntimeVenv -UvCommand $UvCommand -BasePython $selectedBasePython
        if (-not (Test-DispatchVenv -Dir $VenvDir -Python $VenvPython)) {
            Write-Fail "Venv creation failed validation at $VenvDir"
            exit 1
        }
        Write-Ok 'Venv created'
    } else {
        Write-Skip 'Venv already exists'
    }
    Assert-DispatchCandidateBase -Python $VenvPython -BasePython $selectedBasePython

    # The selected MCP extra is part of this candidate's required closure.
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    Remove-ConsoleTrampolines -VenvDir $VenvDir

    # UV resolves the local workspace closure in the root install below, as
    # the POSIX installer does. Only pip needs standalone prerequisite installs.
    if (-not $UvCommand) {
    # zdd (zero-downtime graceful-cutover primitives: routing table + orchestrator).
    # Declared as `agent-zdd` in pyproject but NOT on PyPI, so `uv pip install .`
    # cannot resolve it -- install it from the vendored lib FIRST so the package
    # install below finds the requirement already satisfied.
    $ZddDir = Resolve-Zdd -LibRoot $BuildSrcDir
    if ($ZddDir) {
        # Scrub BEFORE this standalone pre-install too, not just the main
        # install below -- this build reads from the exact same libs/zdd/
        # tree (or, via Resolve-VendoredLib's registry/checkout fallback, a
        # sibling checkout entirely OUTSIDE $PluginDir) and is equally
        # vulnerable to stale build/lib residue shadowing a fresh source
        # change if it runs first without this -- pass $ZddDir explicitly
        # so an external resolved path is reached too, not just libs/*.
        Remove-PluginBuildArtifacts -PluginDir $BuildSrcDir -ExtraDir $ZddDir
        $zddOut = & $VenvPython -I $script:InstallerDependencyPolicy --uv uv -- --python $VenvPython "$ZddDir" 2>&1
        $zddCode = $LASTEXITCODE
        Remove-PluginBuildArtifacts -PluginDir $BuildSrcDir -ExtraDir $ZddDir
        if ($zddCode -ne 0) {
            $ErrorActionPreference = $prevEAP
            Write-Fail "zdd install failed (exit $zddCode)"
            if ($zddOut) { Write-Host ($zddOut | Out-String) }
            exit 1
        }
        Write-Ok 'zdd (graceful-cutover primitives) installed'
    } elseif (Test-ZddInstalled) {
        Write-Skip 'zdd already installed in venv (marketplace layout)'
    } else {
        Write-Fail 'Cannot locate zdd library. Reinstall the agent-dispatch plugin from the marketplace (copilot plugin install agent-dispatch@copilot-extensions), then rerun this installer.'
        exit 1
    }

    # Every OTHER `[tool.uv.sources]` workspace path dep that is a `uv`-
    # editable canonical reference (vendor-pointer-generalization effort,
    # Phase 1: no local copy in a dev checkout at all) needs the exact same
    # standalone pre-install as zdd above, and for the same reason: when
    # `uv` is unavailable the fallback below uses bare `python -m pip`
    # install, which does NOT honor `[tool.uv.sources]` at all -- without a
    # local copy AND without this pre-install, that non-uv path cannot
    # resolve the dependency and may instead try (and fail) to resolve a
    # same-named index package. `plugin-activation` is installed LAST since
    # it imports `dropin_registry`/`plugin_resolve` at module load time.
    foreach ($lib in @(
        @{ Dir = 'dropin-registry'; Pkg = 'agent-dropin-registry'; Display = 'dropin-registry' },
        @{ Dir = 'plugin-resolve'; Pkg = 'agent-plugin-resolve'; Display = 'plugin-resolve' },
        @{ Dir = 'single-instance-lease'; Pkg = 'agent-single-instance-lease'; Display = 'single-instance-lease' },
        @{ Dir = 'agent-procutil'; Pkg = 'agent-procutil'; Display = 'agent-procutil' },
        @{ Dir = 'update-driver'; Pkg = 'agent-update-driver'; Display = 'update-driver' },
        @{ Dir = 'worktree-identity'; Pkg = 'agent-worktree-identity'; Display = 'worktree-identity' },
        @{ Dir = 'process-telemetry'; Pkg = 'agent-process-telemetry'; Display = 'process-telemetry' },
        @{ Dir = 'cli-core'; Pkg = 'agent-cli-core'; Display = 'cli-core' },
        @{ Dir = 'killswitch'; Pkg = 'agent-killswitch'; Display = 'killswitch' },
        @{ Dir = 'plugin-activation'; Pkg = 'agent-plugin-activation'; Display = 'plugin-activation' }
    )) {
        $libDir = Resolve-VendoredLib -LibName $lib.Dir -LibRoot $BuildSrcDir
        if (-not $libDir) {
            Write-Fail "Cannot locate $($lib.Display) library. Reinstall the agent-dispatch plugin from the marketplace (copilot plugin install agent-dispatch@copilot-extensions), then rerun this installer."
            exit 1
        }
        Remove-PluginBuildArtifacts -PluginDir $BuildSrcDir -ExtraDir $libDir
        $libOut = & $VenvPython -I $script:InstallerDependencyPolicy --uv uv -- --python $VenvPython "$libDir" 2>&1
        $libCode = $LASTEXITCODE
        Remove-PluginBuildArtifacts -PluginDir $BuildSrcDir -ExtraDir $libDir
        if ($libCode -ne 0) {
            $ErrorActionPreference = $prevEAP
            Write-Fail "$($lib.Display) install failed (exit $libCode)"
            if ($libOut) { Write-Host ($libOut | Out-String) }
            exit 1
        }
        Write-Ok "$($lib.Display) installed"
    }

    }

    $installPkg = {
        param([string]$Spec)
        # Installing FROM $BuildSrcDir (the durable per-version snapshot, NOT
        # the live payload -- see New-PluginBuildSnapshot) leaves setuptools'
        # own build/lib + *.egg-info staging behind IN that tree -- pip's
        # build isolation covers the *environment* the build runs in, not
        # where the legacy build_meta backend writes intermediate files. Left
        # in place, a stale build/lib/ (or a src-layout package's
        # src/*.egg-info, one level deeper than a root-level glob reaches)
        # can silently shadow fresh src/ on a later install if setuptools'
        # incremental-build mtime check decides nothing "changed". Scrub on
        # every attempt (success or not) so the snapshot directory stays the
        # pristine copy it's supposed to be -- mirrors the POSIX installer's
        # cleanup in install.sh. Also reaches every vendored
        # `[tool.uv.sources]` workspace path dep under libs/<name>/, which
        # is its own independent build root and equally vulnerable -- see
        # Remove-PluginBuildArtifacts's own docstring for the confirmed
        # live incident.
        $scrubArtifacts = { Remove-PluginBuildArtifacts -PluginDir $BuildSrcDir }
        # Scrub BEFORE installing too, not just after: residue already
        # sitting in $BuildSrcDir the moment this call starts (an earlier
        # failed attempt, a re-stamped snapshot, a concurrent process) is
        # what shadows THIS build -- an after-only scrub only protects the
        # NEXT install, not this one. Confirmed live (2026-09-23,
        # copilot-extensions#3444): a truncated recipes_cli.py shipped this
        # way on POSIX and crash-looped a production daemon for ~8h; the
        # Windows path had the identical gap.
        & $scrubArtifacts
        $savedBuildCwd = [IO.Directory]::GetCurrentDirectory()
        Push-Location -LiteralPath $BuildSrcDir -ErrorAction Stop
        try {
            # Scope both PowerShell's filesystem location (used by `&` when
            # spawning native commands) and the .NET process CWD to
            # $BuildSrcDir so installer_dependency_policy.py resolves
            # pyproject.toml inside the snapshot's trusted root rather than
            # a staged $PluginDir or unrelated caller repository.
            [IO.Directory]::SetCurrentDirectory($BuildSrcDir)
            if ($UvCommand) {
                # Each vendored lib's [tool.uv] cache-keys rebuilds it when its
                # source changes, so no per-package cache bust is needed.
                $result = Invoke-UvPipInstallResilient -UvCommand $UvCommand -Arguments @('--python', $VenvPython, $Spec)
                return [pscustomobject]@{ Code = $result.ExitCode; Output = $result.Output }
            } else {
                # The refresh pre-pass's own exit status must gate the real
                # install: if it fails, letting the plain install below run
                # anyway could silently succeed from a cached/existing wheel,
                # defeating the whole stale-wheel guard.
                $preOut = & $VenvPython -I $script:InstallerDependencyPolicy --uv uv -- --python $VenvPython --force-reinstall $Spec 2>&1 | Out-String
                if ($LASTEXITCODE -ne 0) {
                    return [pscustomobject]@{ Code = $LASTEXITCODE; Output = $preOut }
                }
                # The pre-pass above can itself recreate build/egg-info
                # residue before the real install's own build starts below --
                # re-scrub between the two calls so that build isn't shadowed
                # by residue the pre-pass just left behind.
                & $scrubArtifacts
                $out = & $VenvPython -I $script:InstallerDependencyPolicy --uv uv -- --python $VenvPython $Spec 2>&1 | Out-String
            }
            [pscustomobject]@{ Code = $LASTEXITCODE; Output = $out }
        } finally {
            Pop-Location
            [IO.Directory]::SetCurrentDirectory($savedBuildCwd)
            & $scrubArtifacts
        }
    }

    $mcpResult = & $installPkg "$($BuildSrcDir)[mcp]"
    if ($mcpResult.Code -eq 0) {
        Write-Ok 'Package installed: agent-dispatch [mcp]'
    } else {
        Write-Fail 'Selected agent-dispatch [mcp] dependency installation failed'
        Write-Host $mcpResult.Output
        $ErrorActionPreference = $prevEAP
        exit 1
    }
    $ErrorActionPreference = $prevEAP
    Remove-ConsoleTrampolines -VenvDir $VenvDir

    # -- stamp build provenance (version from pyproject -- the single source of
    # truth -- plus git commit/branch) into the deployed package, so the runtime
    # reports its version without importlib.metadata. Best-effort; mirrors
    # agent-worktrees' stamp_build_info. --
    try {
        $pkgDir = & $VenvPython -I -c "import agent_dispatch, os; print(os.path.dirname(agent_dispatch.__file__))" 2>$null
        if ($pkgDir -and (Test-Path $pkgDir)) {
            $repoRoot = (Resolve-Path (Join-Path $PluginDir '..\..')).Path
            & $VenvPython (Join-Path $PSScriptRoot 'stamp_build_info.py') `
                --package-dir $pkgDir --plugin-dir $PluginDir --git-dir $repoRoot 2>&1 |
                ForEach-Object { Write-Step $_ }
        }
    } catch {
        Write-Warn "Build-info stamp skipped: $($_.Exception.Message)"
    }

    # -- binstub (self-provisioning; #1393) -- moved to AFTER the versioned
    # activation + supersession check below (not immediately after the
    # build): a superseded (older, losing) invocation must not republish the
    # shared binstub/resolver surface over whatever a newer, already-active
    # build already published there -- same reasoning as the manifest/
    # verify/PATH/pivot steps this guard already protects.

    }

    # Versioned layout (#581): health-gate the freshly-built slot in isolation,
    # then swap the stable `.venv` link onto it. Everything below (manifest, task
    # launchers, binstub) resolves through `.venv` (the link). No-op in legacy
    # mode. Remember the previously-active version as the gc keep target (a
    # not-yet-cycled daemon may still run it).
    $prevVersion = ''
    # `embody` is only ever imported lazily, inside spawn_factories.
    # make_headless_spawn -- so a bare `import agent_dispatch` never touches
    # it, and a slot that is broken ONLY at that import (as in #2863) would
    # otherwise sail through this gate and only fail on the first real spawn
    # attempt, invisibly to `agent-dispatch health`/`daemon-status`.
    # `__main__` is the CLI entry point (argparse wiring, e.g. the
    # `recipes_cli.register_recipes_commands` import) -- a bare `import
    # agent_dispatch` never touches it either, so a slot whose package
    # content got truncated/corrupted in a way that only breaks `__main__`'s
    # own top-level imports (as in #3419: a partially-written source file
    # produced a published payload silently missing a whole function) would
    # otherwise sail through this gate and only surface on the very next
    # `agent-dispatch <anything>` invocation -- including inside the
    # coordinator's own service, which then crash-loops. Import both
    # explicitly here so each class of defect is caught before a slot is
    # ever activated.
    if ($script:SourceRuntimeIdentity) { Assert-SourceSnapshot -Snapshot $BuildSrcDir }
    if ($VersionedRuntime) {
        $prevVersion = Get-VersionedCurrent
        $prevEAP = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        & $VenvPython -I -c 'import agent_dispatch, agent_dispatch.embody, agent_dispatch.__main__' 2>$null
        $slotOk = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = $prevEAP
        if (-not $slotOk) {
            Write-Fail "Fresh runtime slot failed its health gate (versions/$SrcVersion) -- not activating"
            exit 1
        }
        if (-not (Invoke-VersionedMarkComplete)) { exit 1 }
        Invoke-SupervisorAudit -Event runtime-ready -Reason import-health-gate -Outcome ok
        if ($PrepareOnly) {
            Write-Ok "Prepared runtime: $VenvDir (not activated; retention ends when this command exits)"
            return
        }
        if (-not (Invoke-VersionedActivate)) { exit 1 }
        # The supersession check and the shared publication it protects
        # (the binstub + deploy-manifest, both readable/overwritable by any
        # OTHER concurrent invocation) are NOT atomic unless the SAME global
        # lock spans both: checking, then releasing, then publishing still
        # leaves a gap where a newer installer (or stamp) could activate and
        # publish in between, and this older invocation would still
        # overwrite that newer content with its own stale one. Acquire the
        # global lock NESTED inside the already-held version-scoped
        # buildMutex (consistent with Invoke-VersionedActivate's own
        # established ordering -- see Enter-PluginSnapshotLock's own
        # docstring for why the opposite nesting order would deadlock) and
        # hold it through Deploy-SelfProvisioningBinstub AND Write-Manifest
        # -- the two steps that actually publish shared, version-sensitive
        # content another invocation could race.
        $publishMutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -TimeoutSeconds $script:GlobalActivationLockTimeoutSeconds
        try {
            if (Test-ActivationSupersededNow) {
                # This invocation's own build lost the cross-version
                # activation race -- either caught immediately inside
                # Invoke-VersionedActivate, or only discovered HERE via the
                # LIVE re-check (this invocation could have WON its own
                # activation, only for a newer version to activate before
                # reaching this exact point -- see
                # Test-ActivationSupersededNow's own docstring). Everything
                # below (manifest, verify, PATH, pivot, gc) resolves or
                # reports through THIS invocation's own
                # $VenvPython/$LinkPython -- publishing it now would
                # overwrite the newer build's already-correct manifest with
                # this older build's stale one. Stop here; the already-
                # active newer slot remains fully installed and untouched.
                # Both mutexes are still released normally via their
                # enclosing `finally` blocks.
                Write-Skip "Build $SrcVersion superseded by a newer concurrent build -- skipping remaining publication (manifest, verification, PATH, pivot) for this invocation"
                return
            }
            # Dual-authority re-check, mirroring Invoke-Stamp's own guard
            # but for the OPPOSITE direction: Test-ActivationSupersededNow
            # above only re-reads current-version, which a STAMP action never
            # touches (stamping deliberately defers activation). A newer
            # concurrent stamp can therefore publish a newer stamped-version
            # plus its own binstub/manifest/pivot entirely unnoticed by the
            # check above, and this older install -- having already passed
            # its own activation -- would otherwise overwrite that newer
            # launcher surface with its own stale one. Read stamped-version
            # directly (no interpreter needed, same marker-read pattern as
            # Invoke-Stamp's own dual-authority guard) UNDER this same lock
            # so this observes the true latest stamp, not a stale snapshot.
            $publishStampedVersion = $null
            $publishStampedVersionPath = Join-Path $InstallDir 'stamped-version'
            if (Test-Path $publishStampedVersionPath) {
                $publishStampedVersion = (Get-Content -Path $publishStampedVersionPath -Raw -ErrorAction SilentlyContinue)
                if ($publishStampedVersion) { $publishStampedVersion = $publishStampedVersion.Trim() }
            }
            if ($publishStampedVersion -and (Test-VersionLt -A $SrcVersion -B $publishStampedVersion) -and -not $Force) {
                Write-Skip "Not publishing: source $SrcVersion is older than already-stamped $publishStampedVersion (a newer stamp published first; -Force to override)"
                return
            }
            Assert-DispatchActions @('runtime-activation')
            Deploy-SelfProvisioningBinstub
            Write-Manifest
            # The Picker materializes templates only from its verified active
            # payload roots; this installer does not publish shared pivot data.
            Register-PickerPivot
            Publish-DispatchBasePython -Python $selectedBasePython
        } finally {
            [void]$publishMutex.ReleaseMutex()
            $publishMutex.Dispose()
        }
    } else {
        # Legacy (non-versioned) mode: no supersession concept, no lock.
        Assert-DispatchActions @('runtime-activation')
        Deploy-SelfProvisioningBinstub
        Write-Manifest
        Register-PickerPivot
    }
    } finally {
        $script:InstallerDependencyPolicy = $originalDependencyPolicy
        # Held through the health gate, completion marker, AND activation
        # above (not just the package build/install): a second same-version
        # installer that only waited out the earlier, narrower release
        # point could force-reinstall into this exact versions/<version>
        # venv while THIS process is still validating the slot or has only
        # just activated it, exposing a partially modified "current" runtime
        # to any daemon/CLI invocation racing the swap. Release only once
        # this process's own slot is fully published and the stable `.venv`
        # link (if versioned) has been swapped onto it.
        [void]$buildMutex.ReleaseMutex()
        $buildMutex.Dispose()
    }

    # -- verify (through the stable `.venv` link) --
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $importOk = $false
    for ($i = 0; $i -lt 3; $i++) {
        & $LinkPython -I -c 'import agent_dispatch, agent_dispatch.embody, agent_dispatch.__main__' 2>$null
        if ($LASTEXITCODE -eq 0) { $importOk = $true; break }
        Start-Sleep -Seconds 1
    }
    $ErrorActionPreference = $prevEAP
    if ($importOk) { Write-Ok 'Verification: module imports successfully' }
    else { Write-Fail 'Verification: module import failed'; exit 1 }

    # Versioned layout: prune old slots, keeping current + the previous-good (the
    # slot a not-yet-cycled daemon may still run from) + any live-pid-pinned slot.
    if ($VersionedRuntime -and
        -not (Get-Variable PreserveSupervisors -ValueOnly -ErrorAction SilentlyContinue)) {
        Invoke-VersionedGc -KeepPrev $prevVersion
    }

    # -- PATH --
    $pathDirs = $env:PATH -split ';'
    if ($pathDirs -contains $LocalBin) {
        Write-Ok "PATH: $LocalBin is on PATH"
    } else {
        $currentUserPath = Get-CopilotPersistentEnvironmentVariable -Name 'PATH' -Target 'User'
        if (-not ($currentUserPath -split ';' | Where-Object { $_ -eq $LocalBin })) {
            Set-CopilotPersistentEnvironmentVariable -Name 'PATH' -Value "$LocalBin;$currentUserPath" -Target 'User'
            $env:PATH = "$LocalBin;$env:PATH"
            Write-Ok "PATH: Added $LocalBin to User PATH"
        }
    }

}

function Write-Manifest {
    if ($RetainedRuntime) {
        $nativeError = ''
        $text = Invoke-Hidden -FilePath $VenvPython -ArgList @(
            '-I', '-B', (Join-Path $ScriptDir 'retained_runtime.py'), 'manifest',
            '--root', $InstallDir, '--record', $RetainedRuntime,
            '--expected-record-sha256', $RetainedRuntimeSha256
        ) -ErrorOutput ([ref]$nativeError)
        if ($LASTEXITCODE -ne 0) { throw "Retained manifest validation failed: $text$nativeError" }
        Publish-FileAtomically -Path (Join-Path $InstallDir 'payload-dir') -Content "$PluginDir`n" -Encoding $utf8NoBom
        Publish-FileAtomically -Path (Join-Path $InstallDir 'stamped-version') -Content "$SrcVersion`n" -Encoding $utf8NoBom
        Publish-FileAtomically -Path (Join-Path $InstallDir 'deploy-manifest.json') -Content $text -Encoding $utf8NoBom
        return
    }
    $sourcePath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
    $gitInfo = { param($Path) Get-GitInfo -Path (Split-Path -Parent $Path) }
    $extra = @{}
    if ($NativeWheelSelection) { $extra['runtime_version'] = $SrcVersion }
    if (Get-Variable -Name SourceRuntimeIdentity -Scope Script -ValueOnly -ErrorAction SilentlyContinue) {
        $PluginDir = Join-Path (Join-Path $InstallDir 'snapshots') $SrcVersion
        $ScriptDir = Join-Path $PluginDir 'scripts'
        Assert-SourceRuntime
        $identity = $script:SourceRuntimeIdentity | ConvertFrom-Json
        $extra = @{ runtime_version = $identity.runtime_version; runtime_source = $identity.runtime_source }
        $gitInfo = { param($Path) @{commit=$identity.runtime_source.source_commit; branch=$null; dirty=$false} }
    } else { Assert-SourceRuntime }
    $package = Get-Variable -Name PackageVersion -ValueOnly -ErrorAction SilentlyContinue
    if (-not $package) { $package = $SrcVersion }
    Write-DeployManifest -Service 'agent-dispatch' -Plugin 'agent-dispatch' `
        -InstallPath $InstallDir -PluginPath $PluginDir -VenvPath $LinkDir `
        -GetSourceKind { param($Path) Get-SourceKind -PluginPath $Path } `
        -GetGitInfo $gitInfo `
        -SourcePathOverride $sourcePath -VersionOverride $package -AdditionalFields $extra
}

function Register-PickerPivot {
    # The consumer verifies activation and root identity before publishing v3
    # pointers for both templates. An optional Picker is not an installer dependency.
    Write-Ok 'Picker owns attributed pivot discovery from active payload templates'
}

# -- Coordinator Scheduled Task (default-on on deploy machines) --------------

function Remove-CoordinatorTask {
    # Returns 'removed' | 'blocked' | 'absent'. Unregister-ScheduledTask may need
    # elevation (Access denied) for a task in the root folder. Used by the
    # -NoService client path and by uninstall.
    if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
        return 'absent'
    }
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        return 'blocked'
    }
    return 'removed'
}

function Get-ServiceMode {
    # Resolve the service auto-start mode for this host:
    #   'interactive' -- an interactive (RDP/console) logon is required before the
    #                    box is usable (verified: dev6/cloud1/box1 must be
    #                    RDP-kicked before SSH works). Such a logon ALWAYS precedes
    #                    dispatch, so the non-elevated HKCU logon auto-start is the
    #                    first-class coordinator service -- no elevated boot task.
    #   'boot'        -- default: a true always-on boot service via an elevated S4U
    #                    Scheduled Task (for a genuinely headless box). Degrades to
    #                    the logon auto-start when registration needs elevation.
    # Precedence: the -Interactive switch > the persisted marker > 'boot'.
    if ($Interactive) { return 'interactive' }
    $marker = Join-Path $InstallDir 'service-mode'
    if (Test-Path $marker) {
        try {
            $m = ((Get-Content $marker -Raw -ErrorAction Stop)).Trim().ToLowerInvariant()
            if ($m -eq 'interactive') { return 'interactive' }
            if ($m -eq 'boot') { return 'boot' }
        } catch { }
    }
    if (Get-Command Get-DispatchWindowsTaskLogonType -ErrorAction SilentlyContinue) {
        $taskLogon = Get-DispatchWindowsTaskLogonType
        if ($taskLogon -ceq 'Interactive') { return 'interactive' }
        if ($taskLogon -ceq 'S4U') { return 'boot' }
    }
    return 'boot'
}

function Save-ServiceMode {
    # Persist the service mode so a later `update` (which may not re-pass
    # -Interactive) keeps installing the logon auto-start instead of reverting to
    # the elevated boot task. Kept across a non-purge uninstall (it is config).
    param([Parameter(Mandatory)][ValidateSet('interactive', 'boot')][string]$Mode)
    $marker = Join-Path $InstallDir 'service-mode'
    try { [System.IO.File]::WriteAllText($marker, $Mode, $utf8NoBom) } catch { }
}

function Set-ServiceEnvLoopback {
    # Pin the coordinator to loopback (127.0.0.1) in service.env for interactive
    # mode. Interactive mode targets the Windows-interactive user and ignores the
    # WSL guest, so the NAT vEthernet(WSL) bind -- which needs an elevation-gated
    # firewall rule to be reachable -- is unwanted. Loopback is reachable from the
    # host session with NO elevation on both mirrored and NAT boxes (verified: a
    # NAT box's coordinator was unreachable on its vEthernet IP without the
    # firewall rule, but answered immediately on 127.0.0.1). Idempotent: drops any
    # existing AGENT_DISPATCH_HOST line (active or commented) and appends one
    # ACTIVE pin. The loopback-strip migration above is skipped in interactive
    # mode so this pin survives re-runs.
    $envFile = Join-Path $InstallDir 'service.env'
    $pin = 'AGENT_DISPATCH_HOST=127.0.0.1'
    $kept = @()
    if (Test-Path $envFile) {
        foreach ($l in @(Get-Content $envFile)) {
            if ($l -notmatch '^\s*#?\s*AGENT_DISPATCH_HOST\s*=') { $kept += $l }
        }
    }
    $kept += $pin
    [System.IO.File]::WriteAllText($envFile, (($kept -join "`r`n") + "`r`n"), $utf8NoBom)
    Write-Ok 'Coordinator pinned to loopback 127.0.0.1 (interactive mode: no firewall/elevation; WSL ignored)'
}

function Test-CoordinatorHealthy {
    # True when a coordinator already answers on its rendezvous endpoint. Used to
    # keep the non-elevated fallback idempotent (never start a second instance).
    try {
        $null = & $VenvPython -m agent_dispatch --local health 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Stop-DispatchProcess {
    # Detached services outlive their scheduled task. Scope their inventory
    # before effects, then use the existing birth-pinned native handle owner.
    param([Parameter(Mandatory)][ValidateSet('serve', 'supervise')][string]$Subcommand)
    if ($env:OS -ne 'Windows_NT') { return 0 }

    $root = [IO.Path]::GetFullPath($InstallDir)
    $prefix = $root.TrimEnd('\') + '\'
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $owned = @()
    foreach ($row in $rows) {
        $arguments = @(Get-SupervisorDispatchArguments -CommandLine ([string]$row.CommandLine))
        if (-not $arguments.Count -or $arguments[0] -cne $Subcommand) { continue }
        $executable = [string]$row.ExecutablePath
        $underRoot = $executable -and [IO.Path]::GetFullPath($executable).StartsWith(
            $prefix, [StringComparison]::OrdinalIgnoreCase)
        if (-not $underRoot -and -not (Test-SupervisorInstallMarker `
                -Executable $executable -CommandLine ([string]$row.CommandLine) -Root $root)) { continue }
        $owner = Invoke-CimMethod -InputObject $row -MethodName GetOwnerSid -ErrorAction Stop
        if ($owner.ReturnValue -ne 0) { throw 'Dispatch process user ownership is unavailable' }
        if ($owner.Sid -ne $sid) { continue }
        if (-not $row.CreationDate) { throw 'Dispatch process birth identity is unavailable' }
        $owned += $row
    }

    $endpointFile = Join-Path (Join-Path $InstallDir 'run') 'endpoint.json'
    $endpointText = $null
    if ($Subcommand -eq 'serve' -and (Test-Path -LiteralPath $endpointFile)) {
        $endpointText = Get-Content -LiteralPath $endpointFile -Raw -ErrorAction Stop
        $endpoint = $endpointText | ConvertFrom-Json -ErrorAction Stop
        if (($endpoint.pid -isnot [int] -and $endpoint.pid -isnot [long]) -or $endpoint.pid -le 0) {
            throw 'Dispatch endpoint process identity is invalid'
        }
        if (-not @($owned | Where-Object ProcessId -eq $endpoint.pid).Count) {
            $endpointProcess = @(Get-CimInstance Win32_Process `
                -Filter "ProcessId=$($endpoint.pid)" -ErrorAction Stop)
            if ($endpointProcess.Count) {
                throw 'Dispatch endpoint names an unconfirmed process; no retirement attempted'
            }
        }
    }

    $killed = 0
    foreach ($snapshot in $owned) {
        if (-not (Stop-SupervisorSnapshotProcess -Snapshot $snapshot)) {
            throw 'Dispatch process retirement is unconfirmed; endpoint preserved'
        }
        $killed++
    }
    if ($null -ne $endpointText -and (Test-Path -LiteralPath $endpointFile) -and
        (Get-Content -LiteralPath $endpointFile -Raw -ErrorAction Stop) -ceq $endpointText) {
        Remove-Item -LiteralPath $endpointFile -Force -ErrorAction Stop
    }
    return $killed
}

function Retire-SupervisorProcesses {
    <# Retire every Windows supervisor service generation: the conhost/PowerShell
       wrapper, the singleton master or direct lane, each registrar child
       (schedule/emitter/evaluator/lane), and descendants.  Scheduled Tasks and
       HKCU Run do not own these detached trees, so killing only
       `agent_dispatch supervise` leaves autonomous children from old runtime
       slots alive after an update.  The freshly-installed runtime provides the
       pure, unit-tested process classifier; this installer owns when to invoke
       it. Returns the count retired. #>
    if ($env:OS -ne 'Windows_NT') { return 0 }
    Invoke-SupervisorAudit -Event retire -Reason windows-generation-inventory
    $py = $null
    try {
        $marker = Join-Path $InstallDir 'current-version'
        if (Test-Path -LiteralPath $marker) {
            $current = ([IO.File]::ReadAllText($marker)).Trim()
            if ($current) {
                $candidate = Join-Path $InstallDir "versions\$current\Scripts\python.exe"
                if (Test-Path -LiteralPath $candidate) { $py = $candidate }
            }
        }
    } catch { }
    if (-not $py -and (Test-Path -LiteralPath $VenvPython)) { $py = $VenvPython }
    if (-not $py -and (Test-Path -LiteralPath $LinkPython)) { $py = $LinkPython }
    if (-not $py) {
        return (Retire-SupervisorProcessesFallback)
    }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $raw = @(& $py -m agent_dispatch _retire-supervisors --install-dir $InstallDir 2>&1)
    $rc = $LASTEXITCODE
    Invoke-SupervisorAudit -Event retire -Reason windows-generation-inventory -Outcome $(if ($rc -eq 0) { 'ok' } else { 'fail' }) -ExitCode $rc
    $ErrorActionPreference = $prevEAP
    try {
        $result = Convert-SupervisorRetirementResult -Output $raw
        $retired = @($result.retired).Count
        foreach ($message in @($result.errors)) {
            if ($message) { Write-Warn "Supervisor generation retirement: $message" }
        }
        $enumerationFailed = @($result.errors | Where-Object {
            [string]$_ -like 'process enumeration failed:*'
        }).Count -gt 0
        # A partial termination failure is already classified precisely by the
        # Python helper. Do not run a second, broader classifier over a changed
        # process inventory; report the errors and keep its retired count.
        if ($rc -eq 0 -or -not $enumerationFailed) { return $retired }
    } catch {
        Write-Warn "Supervisor retirement result rejected: $($_.Exception.Message)"
    }
    Write-Warn 'Full supervisor generation inventory failed; using native CIM supervisor-tree retirement'
    return (Retire-SupervisorProcessesFallback)
}

function Retire-SupervisorProcessesFallback {
    <# Native fallback when no installed runtime can run the Python classifier.
       Select only supervise-service wrappers and `agent_dispatch supervise`
       roots, registrar children carrying a supervisor-owned materialized spec,
       then their descendants. Standalone producers are preserved. #>
    if ($env:OS -ne 'Windows_NT') { return 0 }
    try {
        $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop)
        $launcher = [IO.Path]::GetFullPath((Join-Path $InstallDir 'supervise-service.ps1'))
        $runtimeRun = if ($env:AGENT_DISPATCH_RUN_DIR) {
            $env:AGENT_DISPATCH_RUN_DIR
        } else {
            Join-Path $InstallDir 'run'
        }
        $supervisorRun = (
            [IO.Path]::GetFullPath((Join-Path $runtimeRun 'supervisor')).TrimEnd('\') + '\'
        )
        $selected = [System.Collections.Generic.HashSet[int]]::new()
        foreach ($row in $rows) {
            $cmd = [string]$row.CommandLine
            if (-not $cmd) { continue }
            $isWrapper = $cmd.Replace('"', '').IndexOf(
                $launcher,
                [StringComparison]::OrdinalIgnoreCase
            ) -ge 0
            $exe = $null
            $underRoot = $false
            if ($row.ExecutablePath) {
                try {
                    $exe = [IO.Path]::GetFullPath([string]$row.ExecutablePath)
                    $underRoot = $exe.StartsWith(
                        ([IO.Path]::GetFullPath($InstallDir).TrimEnd('\') + '\'),
                        [StringComparison]::OrdinalIgnoreCase
                    )
                } catch { }
            }
            $dispatchArgv = @(Get-SupervisorDispatchArguments -CommandLine $cmd)
            $ownedRuntime = $underRoot -or (Test-SupervisorInstallMarker -Executable $exe -CommandLine $cmd -Root $InstallDir)
            $isSupervisor = $ownedRuntime -and $dispatchArgv.Count -gt 0 -and (
                $dispatchArgv[0] -eq 'supervise'
            ) -and (
                $dispatchArgv.Count -eq 1 -or $dispatchArgv[1] -eq 'serve' -or $dispatchArgv[1].StartsWith('-')
            )
            $specPath = $null
            if ($dispatchArgv.Count -ge 3 -and $dispatchArgv[0] -in @('emitter', 'schedule') -and $dispatchArgv[1] -eq 'serve') {
                $specPath = $dispatchArgv[2]
            } elseif ($dispatchArgv.Count -gt 0 -and $dispatchArgv[0] -eq 'webhook') {
                for ($argument = 1; $argument -lt $dispatchArgv.Count; $argument++) {
                    if ($dispatchArgv[$argument] -eq '--config' -and $argument + 1 -lt $dispatchArgv.Count) {
                        $specPath = $dispatchArgv[$argument + 1]
                    } elseif ($dispatchArgv[$argument].StartsWith('--config=')) {
                        $specPath = $dispatchArgv[$argument].Substring('--config='.Length)
                    }
                }
            }
            $isRegistrarChild = $false
            if ($underRoot -and $specPath) {
                try {
                    $isRegistrarChild = [IO.Path]::GetFullPath($specPath).StartsWith(
                        $supervisorRun, [StringComparison]::OrdinalIgnoreCase
                    )
                } catch { $isRegistrarChild = $false }
            }
            if ($isWrapper -or $isSupervisor -or $isRegistrarChild) {
                [void]$selected.Add([int]$row.ProcessId)
            }
        }
        $changed = $true
        while ($changed) {
            $changed = $false
            foreach ($row in $rows) {
                if (
                    $selected.Contains([int]$row.ParentProcessId) -and
                    $selected.Add([int]$row.ProcessId)
                ) {
                    $changed = $true
                }
            }
        }
        $depth = @{}
        foreach ($processId in $selected) {
            $value = 0
            $cursor = $rows | Where-Object ProcessId -eq $processId | Select-Object -First 1
            $seen = [System.Collections.Generic.HashSet[int]]::new()
            while ($cursor -and $selected.Contains([int]$cursor.ParentProcessId)) {
                if (-not $seen.Add([int]$cursor.ParentProcessId)) { break }
                $value++
                $cursor = $rows | Where-Object ProcessId -eq $cursor.ParentProcessId | Select-Object -First 1
            }
            $depth[$processId] = $value
        }
        $killed = 0
        # Stop roots first so a still-live master cannot replace a child while
        # the snapshot is being retired.
        foreach ($processId in @($selected | Sort-Object { $depth[$_] })) {
            if ($processId -eq $PID) { continue }
            $snapshot = $rows | Where-Object ProcessId -eq $processId | Select-Object -First 1
            if (Stop-SupervisorSnapshotProcess -Snapshot $snapshot) {
                $killed++
            }
        }
        return $killed
    } catch {
        Write-Warn "Native supervisor generation retirement failed: $_"
        return 0
    }
}

function Confirm-CoordinatorRunning {
    # After a start/update, verify a coordinator actually answers AND runs the
    # just-installed build -- catching the "reports success but the old detached
    # build is still serving the rendezvous endpoint" drift (#3602). Compares the
    # running coordinator's health version against the freshly-installed package
    # __version__ (identical string source, so no normalization mismatch). Polls
    # briefly to let a fresh coordinator bind + advertise.
    if (-not (Test-Path $VenvPython)) { return }
    $installed = $null
    try {
        $installed = (& $VenvPython -c 'import agent_dispatch; print(agent_dispatch.__version__)' 2>$null).Trim()
    } catch { $installed = $null }

    $running = $null
    for ($i = 0; $i -lt 12; $i++) {
        try {
            $out = & $VenvPython -m agent_dispatch --local health 2>$null
            if (($LASTEXITCODE -eq 0) -and $out) {
                $h = ($out | Out-String) | ConvertFrom-Json
                if ($h.PSObject.Properties.Name -contains 'version') { $running = $h.version }
                if ($running) { break }
            }
        } catch { }
        Start-Sleep -Seconds 1
    }

    if (-not $running) {
        Write-Warn 'Coordinator did not answer health after start -- check serve-service.log'
        return
    }
    if ($installed -and ($running -ne $installed)) {
        Write-Warn "Coordinator is serving $running but $installed is installed -- a stale build may still hold the endpoint. Re-run: install.ps1 -Action stop; then -Action start"
    } else {
        Write-Ok "Coordinator running (version $running)"
    }
}

function Remove-CoordinatorAutostart {
    # Remove the non-elevated logon auto-start (HKCU Run) if present. Returns
    # $true when one was removed. Idempotent.
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    try {
        if (Get-ItemProperty -Path $runKey -Name $TaskName -ErrorAction SilentlyContinue) {
            Remove-ItemProperty -Path $runKey -Name $TaskName -ErrorAction SilentlyContinue
            return $true
        }
    } catch { }
    return $false
}

function Start-CoordinatorNonElevatedFallback {
    # Non-elevated coordinator service: start it NOW as a detached background
    # process (idempotent via a health probe) and register an HKCU Run key so it
    # (re)starts at each interactive (RDP/console) logon.
    #
    # This is used two ways:
    #   (a) FIRST-CLASS on an -Interactive host (`-Primary`): the box requires an
    #       RDP/console logon before SSH works, so a logon always precedes
    #       dispatch and the Run key always fires -- no boot task, no elevation.
    #   (b) FALLBACK in boot mode when the elevated Scheduled Task can't be
    #       registered (Access denied non-elevated; dotfiles #525).
    # `-Primary` selects the interactive-mode messaging (intended service, not a
    # degraded fallback) and suppresses the "needs elevation" warning.
    param(
        [Parameter(Mandatory)][string]$Launcher,
        [switch]$Primary
    )
    if (-not $Primary) {
        Write-Warn "Coordinator Scheduled Task not registered (registration needs elevation on this host)."
    }
    $taskArgs = "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`""

    if (Test-CoordinatorHealthy) {
        Write-Ok 'Coordinator already running (health ok) -- not starting a second instance'
    } else {
        # Share tier-1 startup with normal clients; its daemon opts out of caller Job cleanup.
        & $LinkPython -m agent_dispatch _ensure-coordinator
        if ($LASTEXITCODE -ne 0 -or -not (Test-CoordinatorHealthy)) {
            throw 'Coordinator ensure failed; see serve-service.log'
        }
        Write-Ok 'Coordinator started through user-mode ensure (health ok)'
    }

    # Durable, non-elevated auto-start at each logon (HKCU Run).
    try {
        $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        New-ItemProperty -Path $runKey -Name $TaskName -Value "conhost.exe $taskArgs" `
            -PropertyType String -Force | Out-Null
        Write-Ok "Logon auto-start registered (HKCU Run '$TaskName') -- durable without elevation"
    } catch {
        Write-Warn "Could not register logon auto-start (HKCU Run): $($_.Exception.Message)"
    }

    if ($Primary) {
        Write-Ok 'Coordinator installed as an interactive logon service (no elevation; starts at each RDP/console logon)'
    } else {
        Write-Step 'This box looks interactive-required. Re-run with -Interactive to make the logon auto-start the intended mode (silences the warning above).'
        Write-Step "Or for a true boot service, run ONCE elevated:  powershell -File `"$PSCommandPath`" -Action install"
    }
}

function Install-CoordinatorTask {
    # Windows owns the coordinator; -NoService preserves a client-only host.
    # After graceful cutover, -NoStart refreshes registration without racing
    # another coordinator.
    param([switch]$NoStart)
    Assert-DispatchActions @('coordinator-replacement')
    $schedulingPolicy = Get-DispatchSchedulingPolicy
    if ($env:OS -eq 'Windows_NT' -and
        ($schedulingPolicy.windows_scheduled_task -ne 'enabled' -or -not $schedulingPolicy.start_coordinator)) {
        if ($schedulingPolicy.windows_scheduled_task -eq 'absent') {
            Remove-DispatchScheduledTaskOnly -Root $InstallDir -Coordinator $TaskName `
                -Supervisor $SupervisorTaskName -Names @($TaskName) -Policy $schedulingPolicy
        }
        $ownedLauncher = Join-Path $InstallDir 'serve-service.ps1'
        Assert-DispatchOrdinaryPath $ownedLauncher
        $refreshOwned = $false
        if ([IO.File]::Exists($ownedLauncher)) {
            $reader = [IO.File]::OpenText($ownedLauncher)
            try { $refreshOwned = $reader.ReadLine() -like '# agent-dispatch coordinator launcher (generated by install.ps1)*' }
            finally { $reader.Dispose() }
        }
        if (-not $refreshOwned) {
            if (-not $NoService -and -not $NoStart) { Invoke-DispatchCoordinatorEnsure }
            return
        }
    }
    if ($NoService) {
        Write-Skip 'Coordinator service skipped; task retirement requires explicit absence'
        return
    }
    if ($env:OS -ne 'Windows_NT') { return }
    $envFile = Join-Path $InstallDir 'service.env'
    if (-not (Test-Path $envFile)) {
        $envDefault = @"
# agent-dispatch coordinator service environment.
# Edit, then: Start-ScheduledTask -TaskName agent-dispatch
# AGENT_DISPATCH_HOST is resolved dynamically at startup by serve-service.ps1
# (mirrored -> 127.0.0.1; NAT -> the vEthernet(WSL) IP). Uncomment only to pin it.
# AGENT_DISPATCH_HOST=127.0.0.1
# AGENT_DISPATCH_PORT=$DefaultPort  # unset = OS-assigned dynamic port (Stage C), advertised via the rendezvous file; uncomment to pin
# AGENT_DISPATCH_DB=%USERPROFILE%\.agent-dispatch\tasks.db   # default; uncomment to override
# AGENT_DISPATCH_TOKEN=                                       # set to require bearer auth
# AGENT_DISPATCH_CONTROL_TOKEN=                               # required to manage producer scopes (and to register evaluators)
# AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=                       # use a stable helper, not a version-slot interpreter
# See docs/configuration.md (Windows coordinator control credential from Vault).
# refuse task creation against an unregistered repo lane; register every real lane first with 'agent-dispatch registrar add-pointer'
# AGENT_DISPATCH_ENFORCE_REGISTERED_REPOS=1
"@
        [System.IO.File]::WriteAllText($envFile, $envDefault, $utf8NoBom)
        Write-Ok "Service env: $envFile (defaults; edit to pin the bind host / add a token)"
    } elseif ($schedulingPolicy.windows_scheduled_task -eq 'enabled') {
        # Migrate stale old-default pins so dynamic resolution/binding takes over,
        # leaving any operator-chosen value untouched:
        #  - AGENT_DISPATCH_HOST=127.0.0.1 (#2888): early (dev39) installs pinned an
        #    ACTIVE loopback host. On a NAT box that pin makes the coordinator bind
        #    loopback -- unreachable from WSL -- because both the launcher and `serve`
        #    skip bind-host resolution whenever AGENT_DISPATCH_HOST is set. The host
        #    is now resolved at startup (mirrored -> 127.0.0.1; NAT -> vEthernet(WSL) IP).
        #  - AGENT_DISPATCH_PORT=9847 (durable-service-transport Stage C): the fixed
        #    default port pin defeats the dynamic bind. The coordinator now binds an
        #    OS-assigned port and advertises it via the rendezvous file, so drop the
        #    old-default pin (discovery-capable clients follow the dynamic port).
        $envLines = Get-Content $envFile
        $migrations = @()
        $newEnvLines = foreach ($envLine in $envLines) {
            if ($envLine -match '^\s*AGENT_DISPATCH_HOST\s*=\s*127\.0\.0\.1\s*$' -and (Get-ServiceMode) -ne 'interactive') {
                $migrations += 'AGENT_DISPATCH_HOST=127.0.0.1 (#2888)'
                '# AGENT_DISPATCH_HOST=127.0.0.1  # migrated (#2888): now resolved dynamically at startup (mirrored -> 127.0.0.1; NAT -> vEthernet(WSL) IP)'
            } elseif ($envLine -match '^\s*AGENT_DISPATCH_PORT\s*=\s*9847\s*$') {
                $migrations += 'AGENT_DISPATCH_PORT=9847 (Stage C)'
                '# AGENT_DISPATCH_PORT=9847  # migrated (Stage C): unset = OS-assigned dynamic port advertised via the rendezvous file; uncomment to pin'
            } else {
                $envLine
            }
        }
        if ($migrations.Count -gt 0) {
            [System.IO.File]::WriteAllText($envFile, (($newEnvLines -join "`r`n") + "`r`n"), $utf8NoBom)
            Write-Ok ("Service env: migrated stale pin(s) -> dynamic: " + ($migrations -join ', '))
        } else {
            Write-Skip "Service env already exists: $envFile"
        }
    }

    $launcher = Join-Path $InstallDir 'serve-service.ps1'
    $launcherBody = @"
# agent-dispatch coordinator launcher (generated by install.ps1). Do not edit;
# edit service.env instead. Loads service.env, then runs `serve`. `serve`
# resolves the bind host per WSL networking mode (mirrored -> 127.0.0.1; NAT ->
# the dynamic vEthernet(WSL) IP, re-resolved on each start) with a bounded retry
# that rides out the logon-before-WSL race on NAT (#2889). All output is teed to
# serve-service.log so a NAT bind failure / retry is diagnosable -- the Scheduled
# Task runs headless (conhost --headless), so console output is otherwise lost.
param([switch]`$ResolveOnly)
`$ErrorActionPreference = 'Stop'
# Resolve the .venv junction's target and launch the slot python DIRECTLY -- never
# *traverse* the junction (a RedirectionGuard task context is blocked from that,
# though it may still *read* the target) -- dotfiles #637. Plain-dir keeps `$_py.
# Resolved up front so the version (`$_slot leaf) is available for the log fallback.
`$_venv = '$($LinkDir -replace "'","''")'
`$_py = '$($LinkPython -replace "'","''")'
`$_slot = ''
`$_root = Split-Path `$_venv
if ((Split-Path -Leaf `$_root) -eq 'versions') { `$_root = Split-Path `$_root }
`$_ver = ''
try { `$_ver = ([IO.File]::ReadAllText((Join-Path `$_root 'current-version'))).Trim() } catch {}
`$_slot = if (`$_ver) { Join-Path `$_root ('versions\' + `$_ver) } else { '' }
`$_py = if (`$_slot) { Join-Path `$_slot 'Scripts\python.exe' } else { '' }
if (`$_slot -and -not [IO.File]::Exists(`$_py)) {
    # Nested immutable slots use the co-deployed resolver's marker/reparse checks.
    `$_savedRtRoot = `$env:AGENT_RT_ROOT
    try {
        `$env:AGENT_RT_ROOT = `$_root
        `$_resolver = Join-Path `$_root 'bin\resolve-runtime.ps1'
        `$_py = ''
        if ([IO.File]::Exists(`$_resolver)) {
            . `$_resolver -TraceMode read-only
            `$_py = `$AgentRtPy
            if (`$_py) { `$_slot = Split-Path (Split-Path `$_py) }
        }
    } finally { `$env:AGENT_RT_ROOT = `$_savedRtRoot }
}
if (-not (`$_py -and (Test-Path -LiteralPath `$_py))) {
    # #742: marker missing/stale -> prefer last-known-good (the last version
    # activate() published) over a raw newest-slot guess, which could bind a
    # still-installing/never-activated slot mid-swap.
    `$_lkg = ''
    try { `$_lkg = ([IO.File]::ReadAllText((Join-Path `$_root 'last-known-good'))).Trim() } catch {}
    if (`$_lkg) { `$_slot = Join-Path `$_root ('versions\' + `$_lkg); `$_py = Join-Path `$_slot 'Scripts\python.exe' }
    if (-not (`$_py -and (Test-Path -LiteralPath `$_py))) { `$_py = ''; `$_slot = '' }
}
if (-not (`$_py -and (Test-Path -LiteralPath `$_py))) { `$_py = Get-ChildItem (Join-Path `$_root 'versions') -Directory -ErrorAction SilentlyContinue | Sort-Object Name | ForEach-Object { Join-Path `$_.FullName 'Scripts\python.exe' } | Where-Object { Test-Path -LiteralPath `$_ } | Select-Object -Last 1; `$_slot = if (`$_py) { Split-Path (Split-Path `$_py) } else { '' } }
if (`$ResolveOnly) {
    if (-not `$_py) { throw 'Task runtime unresolved' }
    Write-Output `$_py
    exit 0
}
`$_service = Join-Path `$_slot 'Lib\site-packages\agent_dispatch\service_launchers\coordinator.ps1'
if (-not [IO.File]::Exists(`$_service)) { throw "Selected Dispatch runtime has no slot-local coordinator launcher: `$_service" }
& `$_service -InstallDir `$PSScriptRoot -RuntimePython `$_py -RuntimeSlot `$_slot
exit `$LASTEXITCODE
"@
    Publish-ServiceLauncher -Path $launcher -Content $launcherBody
    if ($schedulingPolicy.windows_scheduled_task -ne 'enabled') {
        if (-not $NoStart) { Invoke-DispatchCoordinatorEnsure }
        return
    }
    if (-not (Test-DispatchStartIntent -Kind coordinator -Name $TaskName)) { return }
    if (Get-DispatchNativeTask -Name $TaskName -Root $InstallDir) {
        if (-not $NoStart) { Invoke-DispatchCoordinatorEnsure }
        return
    }
    $haveSchedMod = [bool](Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)
    if (-not $haveSchedMod) { throw 'Explicit coordinator scheduling requires ScheduledTasks registration support' }

    # -- Interactive-required host: prefer an Interactive-logon Scheduled Task --
    # Same desktop access as the HKCU Run auto-start it replaces (an interactive
    # logon always precedes dispatch on this class of host), PLUS Task
    # Scheduler's own RestartCount/RestartInterval crash-restart policy, which
    # HKCU Run cannot provide (copilot-extensions#2172). Degrade to the
    # non-elevated logon auto-start only when elevation is unavailable (first
    # install, non-elevated) -- see the interactive-service-mode design.
    if ((Get-ServiceMode) -eq 'interactive') {
        if ($Interactive) { Save-ServiceMode 'interactive' }
        Set-ServiceEnvLoopback
        if ($haveSchedMod -and (Install-InteractiveScheduledTask -Name $TaskName -Launcher $launcher `
                -Description 'agent-dispatch -- portable agent task-queue coordinator (interactive)' -NoStart:$NoStart)) {
            if (-not $NoStart) { Invoke-DispatchCoordinatorEnsure }
            if (Remove-CoordinatorAutostart) {
                Write-Step "Removed the non-elevated logon fallback -- the Scheduled Task supersedes it"
            }
            return
        }
        if ($haveSchedMod) {
            switch (Remove-CoordinatorTask) {
                'removed' { Write-Step 'Removed prior boot Scheduled Task (interactive mode: logon auto-start owns startup)' }
                'blocked' {
                    # The prior boot task was registered by an ELEVATED install, so its
                    # task-file ACL denies a non-elevated Unregister. Left in place it
                    # keeps an -AtLogOn trigger whose action is a bare
                    # `powershell.exe -WindowStyle Hidden` -- which DefTerm/Windows
                    # Terminal ignore, so it FLASHES a console at every logon (the
                    # headless HKCU Run auto-start below is the real service). A routine
                    # non-elevated `update` can't remove it, so surface an actionable
                    # remediation instead of degrading silently. See copilot-extensions#920.
                    Write-Warn "A prior ELEVATED boot Scheduled Task '$TaskName' remains and cannot be removed without elevation -- it flashes a console window at each logon. The headless logon auto-start below supersedes it; to remove the stale task run this ONCE in an elevated PowerShell: Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
                }
                default   { }
            }
        }
        throw 'Explicit coordinator scheduling failed; no alternate startup registration was installed'
    }

    # Use conhost --headless to prevent Windows Terminal from capturing the
    # task's powershell as a visible window/tab when Terminal is the default
    # terminal app. -WindowStyle Hidden alone is ignored by Windows Terminal, so
    # a bare `powershell -WindowStyle Hidden` task surfaces a real console window
    # -- and because the launcher runs the long-lived `-m agent_dispatch serve`
    # in-process, that window persists for the life of the coordinator.
    $action = New-ScheduledTaskAction -Execute 'conhost.exe' `
        -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`"" `
        -WorkingDirectory $InstallDir
    # Two triggers: -AtStartup makes the coordinator a true always-on service that
    # comes up at boot with NO interactive login (essential for a headless box
    # accessed only over SSH); -AtLogOn additionally (re)starts it
    # when the operator logs in (covers a manually-stopped task on a
    # console-driven box). The dev58 bounded bind-host retry
    # (_resolve_bind_host_resilient) rides out the boot-before-WSL race on NAT,
    # where the vEthernet(WSL) IP isn't up yet the instant -AtStartup fires.
    $trigger = @(
        (New-ScheduledTaskTrigger -AtStartup),
        (New-ScheduledTaskTrigger -AtLogOn)
    )
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    # LogonType S4U ("run whether the user is logged on or not", no stored
    # password): the coordinator must run headless. The prior Interactive logon
    # type only ran while the user had an interactive console session, so on a
    # headless SSH-only box the task registered but never fired (observed on
    # a headless SSH-only host: State=Ready, LastRunTime=never). S4U runs it in a non-interactive
    # session at boot; validated binding the vEthernet(WSL) IP on a NAT-mode WSL host and
    # loopback on mirrored hosts. Set-ScheduledTask/Register with S4U succeeds
    # non-elevated (unlike a password-backed Password logon). NOTE: the supervisor
    # task below deliberately stays Interactive -- it spawns embody CLI sessions
    # that need an interactive session, which S4U's non-interactive station lacks.
    $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType S4U -RunLevel Limited

    # Idempotent no-op when nothing changed (mirrors agent-bridge). The coordinator
    # boot task points at a STABLE, self-provisioning launcher ($launcher) that
    # resolves the live version at boot, so its action/trigger/principal are
    # byte-identical across deploys and never need a rewrite. Overwriting an
    # already-S4U task via `Register -Force` still requires elevation -- which a
    # routine non-elevated `update` lacks -- and the failure then starts a *second*,
    # logon-scoped coordinator via the fallback, racing the surviving boot task. So
    # if an existing task already matches the desired action AND is already S4U,
    # leave it untouched (and clear any stale logon fallback so nothing races it).
    if (Get-DispatchNativeTask -Name $TaskName -Root $InstallDir) {
        if (-not $NoStart) { Invoke-DispatchCoordinatorEnsure }
        return
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    # Register-ScheduledTask raises a TERMINATING "Access is denied" on a
    # non-elevated host, which would abort the whole installer with a non-zero
    # exit even though the client (venv + binstub + manifest) is already fully
    # deployed above. Per the plugin-services vision's `degrade-gracefully`
    # behavior, a client-only host (e.g. a field terminal that is not a
    # coordinator) must still complete: trap the failure into the existing
    # non-fatal $regOk path instead of terminating.
    $regOk = $false
    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
            -Settings $settings -Principal $principal `
            -Description 'agent-dispatch -- portable agent task-queue coordinator' | Out-Null
        $regOk = $?
    } catch {
        $regOk = $false
    }
    if ($regOk) { if (-not $NoStart) { Invoke-DispatchCoordinatorEnsure } }
    $ErrorActionPreference = $prevEAP

    if ($regOk) {
        if ($NoStart) {
            Write-Ok "Coordinator boot task registered (Scheduled Task '$TaskName'); not started -- the graceful cutover already brought the new coordinator up"
        } else {
            Write-Ok "Coordinator service installed + started (Scheduled Task '$TaskName')"
        }
        # The Scheduled Task now owns startup -- drop any non-elevated logon
        # fallback from a prior unprivileged install so two coordinators don't race.
        if (Remove-CoordinatorAutostart) {
            Write-Step "Removed the non-elevated logon fallback -- the Scheduled Task supersedes it"
        }
    } else {
        throw 'Explicit coordinator scheduling failed; no alternate startup registration was installed'
    }
}

# -- Embody supervisor Scheduled Task (Windows; label-gated) ----------------
#
# The Windows peer of the Linux systemd supervisor unit (cross-platform-parity).
# Runs `agent-dispatch supervise --all-repos`, turning queued LABELED tasks into
# host embody autopilots. `--all-repos` avoids the lane-scoping gotcha (a short
# `--repo owner/name` filters every task out), which makes the label opt-in the
# ONLY thing between the supervisor and embodying *every* queued task -- so the
# task is enabled only when supervisor.env sets AGENT_DISPATCH_SUPERVISE_LABELS.
# See #2869.

function Test-SupervisorLabelsConfigured {
    param([string]$EnvFile = (Join-Path $InstallDir 'supervisor.env'))
    # True when the env file declares a non-empty AGENT_DISPATCH_SUPERVISE_LABELS.
    if (-not (Test-Path $EnvFile)) { return $false }
    foreach ($line in Get-Content $EnvFile) {
        if ($line -match '^\s*AGENT_DISPATCH_SUPERVISE_LABELS\s*=\s*(.+?)\s*$') {
            $val = $Matches[1].Trim().Trim('"').Trim("'")
            $val = ($val -replace '[\s,]', '')
            if ($val -ne '') { return $true }
        }
    }
    return $false
}

function Test-SupervisorProfileName {
    param([Parameter(Mandatory)][string]$Name)
    return ($Name -match '^[A-Za-z0-9_-]+$')
}

# The supervisor MODE: 'serve' runs the single master registrar daemon
# (`supervise serve --legacy-env`, reconciling declared pools + legacy env
# profiles, each in its own subprocess); anything else (blank/'legacy') runs the
# classic direct `supervise --label...` embody loop.
function Get-SupervisorMode {
    param([string]$EnvFile = (Join-Path $InstallDir 'supervisor.env'))
    if (Test-Path $EnvFile) {
        foreach ($line in Get-Content $EnvFile) {
            if ($line -match '^\s*AGENT_DISPATCH_SUPERVISE_MODE\s*=\s*(.+?)\s*$') {
                if ($Matches[1].Trim().Trim('"').Trim("'") -eq 'serve') { return 'serve' }
            }
        }
    }
    return 'legacy'
}

function Get-SupervisorTaskName {
    param([string]$ProfileName)
    if ([string]::IsNullOrEmpty($ProfileName)) { return $SupervisorTaskName }
    return "$SupervisorTaskName-$ProfileName"
}

function Get-SupervisorProfileEnvFile {
    param([Parameter(Mandatory)][string]$ProfileName)
    return (Join-Path $SupervisorProfileDir "$ProfileName.env")
}

function Get-SupervisorProfileFiles {
    if (-not (Test-Path $SupervisorProfileDir)) { return @() }
    $files = @(Get-ChildItem -Path $SupervisorProfileDir -Filter '*.env' -File -ErrorAction SilentlyContinue)
    foreach ($f in $files) {
        if (Test-SupervisorProfileName -Name $f.BaseName) {
            $f
        } else {
            Write-Warn "Skipping unsafe supervisor profile name: $($f.BaseName)"
        }
    }
}

function Remove-SupervisorTask {
    param([string]$Name = $SupervisorTaskName, [string]$Reason = "lifecycle-$Action")
    # Returns 'removed' | 'blocked' | 'absent'. Mirrors Remove-CoordinatorTask.
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) { return 'absent' }
    if (-not (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue)) {
        return 'absent'
    }
    Invoke-SupervisorTaskAction -Operation stop -Name $Name -Reason $Reason
    Invoke-SupervisorAudit -Event remove -Reason $Reason -Name $Name
    Unregister-ScheduledTask -TaskName $Name -Confirm:$false -ErrorAction SilentlyContinue
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        $script:SupervisorReconcileFailed = $true
        Invoke-SupervisorAudit -Event remove -Reason $Reason -Name $Name -Outcome fail
        return 'blocked'
    }
    Invoke-SupervisorAudit -Event remove -Reason $Reason -Name $Name -Outcome ok
    return 'removed'
}

function Remove-SupervisorAutostart {
    param([string]$Name = $SupervisorTaskName)
    # Remove the supervisor's non-elevated logon auto-start (HKCU Run) if present.
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    try {
        if (Get-ItemProperty -Path $runKey -Name $Name -ErrorAction SilentlyContinue) {
            Remove-ItemProperty -Path $runKey -Name $Name -ErrorAction SilentlyContinue
            return $true
        }
    } catch { }
    return $false
}

function Remove-AllSupervisorTasks {
    $reason = if ($NoSupervisor) { 'explicit-no-supervisor' } elseif ($NoService) { 'explicit-client-only' } else { "lifecycle-$Action" }
    switch (Remove-SupervisorTask -Name $SupervisorTaskName -Reason $reason) {
        'removed' { Write-Step "Removed supervisor task '$SupervisorTaskName'" }
        default   { }
    }
    [void](Remove-SupervisorAutostart -Name $SupervisorTaskName)
    if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
        $tasks = @(Get-ScheduledTask -TaskName "$SupervisorTaskName-*" -ErrorAction SilentlyContinue)
        foreach ($task in $tasks) {
            $name = $task.TaskName
            switch (Remove-SupervisorTask -Name $name -Reason $reason) {
                'removed' { Write-Step "Removed supervisor profile task '$name'" }
                'blocked' { Write-Skip "Supervisor profile task '$name' present but not removable without elevation -- run elevated to remove it" }
                default   { }
            }
        }
    }
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    try {
        $props = Get-ItemProperty -Path $runKey -ErrorAction SilentlyContinue
        if ($props) {
            foreach ($p in $props.PSObject.Properties) {
                if ($p.Name -like "$SupervisorTaskName-*") {
                    Remove-ItemProperty -Path $runKey -Name $p.Name -ErrorAction SilentlyContinue
                    Write-Step "Removed supervisor profile logon auto-start '$($p.Name)'"
                }
            }
        }
    } catch { }
}

function Remove-OrphanSupervisorProfiles {
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) { return }
    $tasks = @(Get-ScheduledTask -TaskName "$SupervisorTaskName-*" -ErrorAction SilentlyContinue)
    foreach ($task in $tasks) {
        $name = $task.TaskName
        $profile = $name.Substring($SupervisorTaskName.Length + 1)
        $envFile = Get-SupervisorProfileEnvFile -ProfileName $profile
        if ((-not (Test-SupervisorProfileName -Name $profile)) -or (-not (Test-Path $envFile))) {
            switch (Remove-SupervisorTask -Name $name -Reason orphan-profile) {
                'removed' { Write-Ok "Removed orphan supervisor profile task: $name" }
                'blocked' { Write-Skip "Orphan supervisor profile task '$name' present but not removable without elevation" }
                default   { }
            }
        }
    }
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    try {
        $props = Get-ItemProperty -Path $runKey -ErrorAction SilentlyContinue
        if ($props) {
            foreach ($p in $props.PSObject.Properties) {
                if ($p.Name -like "$SupervisorTaskName-*") {
                    $profile = $p.Name.Substring($SupervisorTaskName.Length + 1)
                    $envFile = Get-SupervisorProfileEnvFile -ProfileName $profile
                    if ((-not (Test-SupervisorProfileName -Name $profile)) -or (-not (Test-Path $envFile))) {
                        Remove-ItemProperty -Path $runKey -Name $p.Name -ErrorAction SilentlyContinue
                        Write-Ok "Removed orphan supervisor profile logon auto-start: $($p.Name)"
                    }
                }
            }
        }
    } catch { }
}

function Remove-ProfileSupervisorTasks {
    # MODE=serve: the master daemon runs each legacy profile itself (--legacy-env),
    # so every per-profile task (agent-dispatch-supervisor-<name>) is redundant.
    # Retire them all; their .env files stay for the daemon to read. The "-*" glob
    # requires a char after the dash, so the primary task is never matched.
    if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
        $tasks = @(Get-ScheduledTask -TaskName "$SupervisorTaskName-*" -ErrorAction SilentlyContinue)
        foreach ($task in $tasks) {
            $name = $task.TaskName
            switch (Remove-SupervisorTask -Name $name -Reason master-profile-migration) {
                'removed' { Write-Ok "Retired per-profile task (MODE=serve; the daemon runs it): $name" }
                'blocked' { Write-Skip "Per-profile task '$name' present but not removable without elevation" }
                default   { }
            }
        }
    }
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    try {
        $props = Get-ItemProperty -Path $runKey -ErrorAction SilentlyContinue
        if ($props) {
            foreach ($p in $props.PSObject.Properties) {
                if ($p.Name -like "$SupervisorTaskName-*") {
                    Remove-ItemProperty -Path $runKey -Name $p.Name -ErrorAction SilentlyContinue
                    Write-Ok "Retired per-profile logon auto-start (MODE=serve): $($p.Name)"
                }
            }
        }
    } catch { }
}

function Install-InteractiveScheduledTask {
    <#
      Idempotent Interactive-logon-type Scheduled Task installer shared by the
      coordinator and supervisor on an interactive-service-mode host. An
      -AtLogOn task with LogonType Interactive/RunLevel Limited gets the SAME
      desktop access as the historical HKCU Run auto-start it replaces (embody
      CLI/mux sessions need an interactive station -- S4U's non-interactive
      station, used by the headless boot-mode coordinator, cannot provide one),
      but ALSO gets Task Scheduler's own RestartCount/RestartInterval
      crash-restart policy, which HKCU Run cannot: closing the "who restarts
      the watchdog after it dies mid-session" gap (copilot-extensions#2172).

      Register-ONCE model, same as the boot-mode supervisor task below: a
      non-elevated call that finds the task already registered (as an
      Interactive-logon task -- a mismatched leftover, e.g. a stale S4U boot
      task, is NOT treated as a match) must never re-register (Register -Force
      needs elevation); it just cycles (stop/start) the task onto the freshly
      activated launcher slot, which resolves the current version itself. First
      registration needs ONE elevated run.

      Existing tasks are preserved without enabling, restarting or rewriting
      them. Missing-task registration is explicit; unavailable cmdlets and
      registration failures throw rather than installing alternate startup.
    #>
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Launcher,
        [Parameter(Mandatory)][string]$Description,
        [string]$WorkingDirectory = $InstallDir,
        [switch]$NoStart
    )

    if (-not (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)) {
        throw 'Explicit interactive scheduling requires ScheduledTasks registration support'
    }

    $existingTask = Get-DispatchNativeTask -Name $Name -Root $InstallDir -Required
    if ($existingTask) { return $true }
    $action = New-ScheduledTaskAction -Execute 'conhost.exe' `
        -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`"" `
        -WorkingDirectory $WorkingDirectory
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $taskLogon = if (Get-Command Get-DispatchWindowsTaskLogonType -ErrorAction SilentlyContinue) {
        Get-DispatchWindowsTaskLogonType
    } else { $null }
    if ($taskLogon -ceq 'S4U') {
        $trigger = @(
            (New-ScheduledTaskTrigger -AtStartup),
            (New-ScheduledTaskTrigger -AtLogOn)
        )
        $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType S4U -RunLevel Limited
    } else {
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $regOk = $false
    try {
        Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger `
            -Settings $settings -Principal $principal `
            -Description $Description | Out-Null
        $regOk = $?
    } catch {
        $regOk = $false
    }
    $ErrorActionPreference = $prevEAP
    if (-not $regOk) {
        throw 'Explicit interactive task registration failed; no alternate startup was installed'
    }
    Write-Ok "$Description registered (Scheduled Task '$Name'; runtime readiness is independent)"
    return $true
}

function Start-DispatchDetachedLogonLauncher {
    param(
        [Parameter(Mandatory)][string]$Launcher,
        [string[]]$LauncherArguments = @(),
        [switch]$Ensure,
        [string]$Python = $LinkPython
    )
    $spawn = @'
import base64
import hashlib
import json
import sys
from pathlib import Path
from agent_procutil import spawn_daemon
from agent_procutil.owned_process import run_caller_owned

ensure = sys.argv[2] == 'ensure'
command = sys.argv[3:]
launcher = Path(command[command.index('-File') + 1])
profile = Path(command[command.index('-EnvFile') + 1]) if ensure else None
generation = hashlib.sha256(profile.read_bytes()).hexdigest() if profile is not None else None
with launcher.open(encoding='utf-8-sig') as stream:
    if stream.readline().strip() != '# agent-dispatch-supervisor-launch-v1':
        raise ValueError('Supervisor launcher does not support launch description v1')
result = run_caller_owned(
    [*command, '-DescribeLaunch'], cwd=sys.argv[1], timeout=30,
    max_stdout_bytes=512 * 1024, max_stderr_bytes=65536,
)
if result.returncode != 0:
    raise RuntimeError(
        'Supervisor launch description failed: '
        + result.stderr
    )
description = json.loads(base64.b64decode(result.stdout.strip(), validate=True).decode('utf-8'))
if (
    not isinstance(description, dict)
    or set(description) != {'version', 'executable', 'arguments', 'log_path'}
    or type(description['version']) is not int or description['version'] != 1
    or not isinstance(description['executable'], str)
    or not Path(description['executable']).is_absolute()
    or not Path(description['executable']).is_file()
    or not isinstance(description['arguments'], list)
    or not all(isinstance(value, str) for value in description['arguments'])
    or not isinstance(description['log_path'], str)
):
    raise ValueError('Invalid supervisor launch description v1')
if ensure:
    import inspect
    from agent_dispatch.supervisor_lane_status import ensure as ensure_profile
    arguments = description['arguments']
    module = arguments.index('agent_dispatch')
    options = {'generation': generation}
    if 'pending_on_timeout' in inspect.signature(ensure_profile).parameters:
        options['pending_on_timeout'] = True
    readiness = ensure_profile(Path(sys.argv[1]), profile, arguments[module + 1:], **options)
    if readiness.get('status') == 'first-cycle-pending':
        print(
            'WARNING: The supervisor is running, but its first cycle is not complete yet.',
            file=sys.stderr,
        )
    raise SystemExit(0)
spawn_daemon(
    [description['executable'], '-X', 'agent_dispatch_install_dir=' + sys.argv[1],
     *description['arguments']], cwd=sys.argv[1],
    log_path=description['log_path'],
    env_overrides={'PYTHONUTF8': '1', 'AGENT_DISPATCH_INSTALL_DIR': sys.argv[1]},
    console_children=True,
)
'@
    $application = Get-Command powershell.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    $windowsPowerShell = if ($application) { $application.Source } else { $null }
    if (-not $windowsPowerShell -or -not [IO.Path]::IsPathRooted($windowsPowerShell) -or
        -not (Test-Path -LiteralPath $windowsPowerShell -PathType Leaf)) {
        throw 'Could not resolve a usable Windows PowerShell application (powershell.exe)'
    }
    $windowsPowerShell = (Get-Item -LiteralPath $windowsPowerShell -ErrorAction Stop).FullName
    $launchMode = if ($Ensure) { 'ensure' } else { 'launch' }
    $pythonPrefix = if ($Ensure) { @('-I', '-B') } else { @() }
    & $Python @pythonPrefix -c $spawn $InstallDir $launchMode $windowsPowerShell -NoProfile -ExecutionPolicy Bypass `
        -File $Launcher @LauncherArguments
    if ($LASTEXITCODE -ne 0) {
        $failureMessage = if ($Ensure) {
            "Could not confirm supervisor readiness for '$Launcher' outside the installer Job"
        } else {
            "Could not launch durable service '$Launcher' outside the installer Job"
        }
        throw "$failureMessage (exit code $LASTEXITCODE)"
    }
}

function Install-SupervisorLogonAutostart {
    # Interactive-mode supervisor: start it now (detached) and register an HKCU
    # Run key so it (re)starts at each interactive logon. An interactive logon
    # station is actually the RIGHT fit for the supervisor (it spawns embody CLI
    # sessions that need one), so this is a clean first-class path, not a fallback.
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Launcher,
        [Parameter(Mandatory)][string]$EnvFile
    )
    $taskArgs = "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`" -EnvFile `"$EnvFile`""
    # Install-SupervisorTask retires every prior wrapper/master/child generation
    # ONCE before reconciling all primary/profile launchers. Do not repeat a
    # process-wide stop here: doing so would kill siblings started earlier in the
    # same profile pass.
    Invoke-SupervisorAudit -Event start -Reason logon-launcher -Name $Name -EnvFile $EnvFile
    Start-DispatchDetachedLogonLauncher -Launcher $Launcher -LauncherArguments @('-EnvFile', $EnvFile)
    Invoke-SupervisorAudit -Event start -Reason logon-launcher -Name $Name -EnvFile $EnvFile -Outcome ok
    try {
        $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        New-ItemProperty -Path $runKey -Name $Name -Value "conhost.exe $taskArgs" `
            -PropertyType String -Force | Out-Null
        Write-Ok "Embody supervisor installed as an interactive logon service (HKCU Run '$Name'; no elevation)"
    } catch {
        Write-Warn "Could not register supervisor logon auto-start '$Name' (HKCU Run): $($_.Exception.Message)"
    }
}

function Write-SupervisorDefaultEnv {
    $envFile = Join-Path $InstallDir 'supervisor.env'
    if (-not (Test-Path $envFile)) {
        $envDefault = @"
# agent-dispatch embody supervisor environment.
# Edit, then: Start-ScheduledTask -TaskName agent-dispatch-supervisor
#
# SAFETY: the supervisor turns queued tasks into AUTONOMOUS embody sessions. It
# runs with --all-repos, so it is GATED by an explicit label opt-in: only queued
# tasks carrying one of these labels are embodied. With NO labels set, the task
# is left DISABLED -- a label-less supervisor would embody EVERY queued task
# (handoffs, interactive worktree-pinned tasks, ...), which is unsafe.
#
# Opt-in labels, comma- or space-separated (REQUIRED to enable the task):
AGENT_DISPATCH_SUPERVISE_LABELS=
# Poll interval, seconds (default 30):
AGENT_DISPATCH_SUPERVISE_INTERVAL=30
# Max concurrent in-flight embodies (default 1 = max-one-active):
AGENT_DISPATCH_SUPERVISE_MAX_CONCURRENT=1
# Max failed spawn attempts before a task is dead-lettered (default 3; 0=disable):
AGENT_DISPATCH_SUPERVISE_MAX_ATTEMPTS=3
# Per-label overrides of MAX_ATTEMPTS (space- or comma-separated LABEL=N pairs),
# e.g. "code-review=3 nightly-scan=1" so raising one
# label's bound never revives another label's stale tasks (N=0 = retry forever):
AGENT_DISPATCH_SUPERVISE_LABEL_MAX_ATTEMPTS=
# Default embody backend: 'headless' (default) embodies each claimed task as a
# headless agent-bridge ACP session (no mux, no CLI-start-prompt); 'cli' makes the
# lane a CLI-backed autopilot worktree session. Leave blank for the headless default.
AGENT_DISPATCH_SUPERVISE_EMBODY_BACKEND=
# Per-label overrides (comma/space list; each must also be in SUPERVISE_LABELS):
#   CLI_LABELS      -- force these labels to a CLI autopilot (opt-out on a headless lane)
#   HEADLESS_LABELS -- force these labels headless (opt-in when EMBODY_BACKEND=cli)
AGENT_DISPATCH_SUPERVISE_CLI_LABELS=
AGENT_DISPATCH_SUPERVISE_HEADLESS_LABELS=
# agent-bridge agent name used for headless embody bodies (default: task-worker):
AGENT_DISPATCH_SUPERVISE_HEADLESS_AGENT=
# Extra raw flags appended to the invocation (advanced; e.g. fleet mode:
#   --pool host-a,host-b --origin anomalous-potato):
AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=
# Supervisor MODE (migration opt-in; default: the classic direct embody loop):
#   serve -- run the single MASTER registrar daemon (supervise serve --legacy-env)
#            instead of the direct loop. It reconciles declared pools (registrar
#            pointers) PLUS this host's legacy profiles (supervisor.env +
#            supervisors/*.env, via --legacy-env), each in its own subprocess, and
#            is self-gating (only labeled units run). In this mode the installer
#            stops creating per-profile tasks and retires any it created.
# Leave blank for the classic per-host direct supervisor.
AGENT_DISPATCH_SUPERVISE_MODE=
# MODE=serve only: explicit machine scope for this host's daemon. Recommended in a
# service context -- CWD-based identity resolution can fail there, and without a
# machine the daemon SKIPS every machine-pinned declaration (the downstream tracker).
# Leave blank to fall back to the host node name at runtime; set to this host's
# alias to pin it explicitly.
AGENT_DISPATCH_SUPERVISE_MACHINE=
"@
        [System.IO.File]::WriteAllText($envFile, $envDefault, $utf8NoBom)
        Write-Ok "Supervisor env: $envFile (no labels -> inert; configure labels then explicitly enable the native task)"
    } else {
        Write-Skip "Supervisor env already exists: $envFile"
    }
    return $envFile
}

function Write-SupervisorLauncher {
    # Launcher: loads supervisor.env, builds the supervise argv (labels -> repeated
    # --label flags), and hard-refuses a label-less run (defense-in-depth: the
    # registration below leaves it disabled without labels, but a hand-enable must
    # not embody everything). supervise logs to STDERR, so -- as with the
    # coordinator launcher -- drop to 'Continue' for the invocation so native
    # stderr is captured, not a terminating NativeCommandError.
    $launcher = Join-Path $InstallDir 'supervise-service.ps1'
    $launcherBody = @"
# agent-dispatch-supervisor-launch-v1
param(
    [string]`$EnvFile = (Join-Path `$PSScriptRoot 'supervisor.env'),
    [switch]`$DescribeLaunch,
    [switch]`$ResolveOnly
)
# agent-dispatch embody supervisor launcher (generated by install.ps1; #2869).
# Do not edit; edit supervisor.env or supervisors/<name>.env instead.
`$ErrorActionPreference = 'Stop'
# Resolve the selected slot before any environment, label or log startup work.
`$_venv = '$($LinkDir -replace "'","''")'
`$_py = '$($LinkPython -replace "'","''")'
`$_slot = ''
`$_root = Split-Path `$_venv
if ((Split-Path -Leaf `$_root) -eq 'versions') { `$_root = Split-Path `$_root }
`$_ver = ''
try { `$_ver = ([IO.File]::ReadAllText((Join-Path `$_root 'current-version'))).Trim() } catch {}
`$_slot = if (`$_ver) { Join-Path `$_root ('versions\' + `$_ver) } else { '' }
`$_py = if (`$_slot) { Join-Path `$_slot 'Scripts\python.exe' } else { '' }
if (-not (`$_py -and (Test-Path -LiteralPath `$_py))) {
    `$_lkg = ''
    try { `$_lkg = ([IO.File]::ReadAllText((Join-Path `$_root 'last-known-good'))).Trim() } catch {}
    if (`$_lkg) { `$_slot = Join-Path `$_root ('versions\' + `$_lkg); `$_py = Join-Path `$_slot 'Scripts\python.exe' }
    if (-not (`$_py -and (Test-Path -LiteralPath `$_py))) { `$_py = ''; `$_slot = '' }
}
if (-not (`$_py -and (Test-Path -LiteralPath `$_py))) { `$_py = Get-ChildItem (Join-Path `$_root 'versions') -Directory -ErrorAction SilentlyContinue | Sort-Object Name | ForEach-Object { Join-Path `$_.FullName 'Scripts\python.exe' } | Where-Object { Test-Path -LiteralPath `$_ } | Select-Object -Last 1; `$_slot = if (`$_py) { Split-Path (Split-Path `$_py) } else { '' } }
if (`$ResolveOnly) {
    if (-not `$_py) { throw 'Task runtime unresolved' }
    Write-Output `$_py
    exit 0
}
`$_service = Join-Path `$_slot 'Lib\site-packages\agent_dispatch\service_launchers\supervisor.ps1'
if (-not [IO.File]::Exists(`$_service)) { throw "Selected Dispatch runtime has no slot-local supervisor launcher: `$_service" }
& `$_service -InstallDir `$PSScriptRoot -RuntimePython `$_py -RuntimeSlot `$_slot -EnvFile `$EnvFile -DescribeLaunch:`$DescribeLaunch
exit `$LASTEXITCODE
"@
    Publish-ServiceLauncher -Path $launcher -Content $launcherBody
    return $launcher
}

function Restart-SupervisorTaskInPlace {
    <# Cycle an ALREADY-REGISTERED supervisor Scheduled Task onto the freshly-
       activated slot, NON-ELEVATED. The task's action points at a STABLE launcher
       path that resolves the active slot via the current-version marker, so the
       task DEFINITION never changes across updates -- only the launcher content +
       the active slot do. Re-registering would need elevation; restarting does
       not. The conhost --headless launcher detaches the daemon from the task's
       tracked tree. Install-SupervisorTask therefore retires the full
       detached wrapper/master/child inventory once before it reconciles every
       primary/profile task; this per-task helper only resets and starts its own
       registration so sibling profiles are not killed mid-pass. #>
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$EnvFile,
        [Parameter(Mandatory)][string]$Mode,
        [Parameter(Mandatory)][string]$DisplayName
    )
    if ($Mode -eq 'serve' -or (Test-SupervisorLabelsConfigured -EnvFile $EnvFile)) {
        Invoke-SupervisorTaskAction -Operation enable -Name $Name -Reason configured-opt-in
        $succeeded = $script:SupervisorActionSucceeded
        Invoke-SupervisorTaskAction -Operation stop -Name $Name -Reason runtime-refresh
        $succeeded = $succeeded -and $script:SupervisorActionSucceeded
        Invoke-SupervisorTaskAction -Operation start -Name $Name -Reason runtime-refresh
        if ($succeeded -and $script:SupervisorActionSucceeded) {
            Write-Ok "$DisplayName refreshed in place (Scheduled Task '$Name'; restarted onto the new build -- no re-register, no elevation)"
        }
    } else {
        Invoke-SupervisorTaskAction -Operation stop -Name $Name -Reason installer-inert
        $succeeded = $script:SupervisorActionSucceeded
        Invoke-SupervisorTaskAction -Operation disable -Name $Name -Reason installer-inert
        if ($succeeded -and $script:SupervisorActionSucceeded) { Write-Ok "$DisplayName INERT (no opt-in label; task disabled)" }
    }
}

function Install-SupervisorTaskInstance {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$EnvFile,
        [Parameter(Mandatory)][string]$Launcher,
        [Parameter(Mandatory)][string]$DisplayName
    )
    $existingNative = Get-DispatchNativeTask -Name $Name -Root $InstallDir
    if ($existingNative) {
        Invoke-DispatchSupervisorEnsure -Name $Name -EnvFile $EnvFile -Launcher $Launcher
        if ($existingNative.State -ne 'Disabled') { $script:SupervisorReconciledNames[$Name] = $true }
        return
    }

    # MODE=serve runs the self-gating master daemon, so it is enabled
    # unconditionally (no label opt-in); the direct loop stays label-gated.
    $mode = Get-SupervisorMode -EnvFile $EnvFile
    if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
        $priorTask = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        if ($priorTask -and $priorTask.State -eq 'Disabled') {
            Invoke-SupervisorAudit -Event selection -Reason prior-native-disabled -Name $Name -EnvFile $EnvFile -Outcome skipped
            Write-Skip "$DisplayName remains disabled; explicit native enablement is required"
            return
        }
    }

    # Interactive-required host: prefer an Interactive-logon Scheduled Task (same
    # desktop access as the HKCU Run auto-start it replaces, PLUS Task
    # Scheduler's own crash-restart policy -- copilot-extensions#2172); degrade
    # to the non-elevated logon auto-start only when elevation is unavailable.
    # Only when a label opt-in is configured (else stay inert, like the
    # disabled-task case).
    if ((Get-ServiceMode) -eq 'interactive') {
        if ($mode -eq 'serve' -or (Test-SupervisorLabelsConfigured -EnvFile $EnvFile)) {
            Invoke-SupervisorAudit -Event restart -Reason interactive-task-refresh -Name $Name -EnvFile $EnvFile
            if (Install-InteractiveScheduledTask -Name $Name -Launcher $Launcher `
                    -Description 'agent-dispatch -- embody + companion supervisor (interactive)') {
                Invoke-DispatchSupervisorEnsure -Name $Name -EnvFile $EnvFile -Launcher $Launcher
                if (Test-DispatchStartIntent -Kind supervisor -Name $Name) {
                    $script:SupervisorReconciledNames[$Name] = $true
                    Invoke-SupervisorAudit -Event restart -Reason interactive-task-refresh -Name $Name -EnvFile $EnvFile -Outcome ok
                } else {
                    $script:SupervisorReconcileFailed = $true
                    Invoke-SupervisorAudit -Event restart -Reason interactive-task-refresh -Name $Name -EnvFile $EnvFile -Outcome fail
                    Write-Warn "$DisplayName interactive task activation is unconfirmed"
                }
                if (Remove-SupervisorAutostart -Name $Name) {
                    Write-Step "Removed the non-elevated logon fallback -- the Scheduled Task supersedes it"
                }
                return
            }
            # Elevation unavailable (first install, non-elevated): degrade to the
            # non-elevated logon auto-start, exactly as before this task-based
            # path existed.
            switch (Remove-SupervisorTask -Name $Name) {
                'removed' { Write-Step "Removed prior supervisor Scheduled Task '$Name' (interactive mode)" }
                default   { }
            }
            throw 'Explicit supervisor scheduling failed; no alternate startup registration was installed'
        }
        switch (Remove-SupervisorTask -Name $Name) {
            'removed' { Write-Step "Removed prior supervisor Scheduled Task '$Name' (interactive mode)" }
            default   { }
        }
        if (Remove-SupervisorAutostart -Name $Name) { Write-Step "Removed supervisor logon auto-start '$Name' (no opt-in label)" }
        Write-Ok "$DisplayName INERT (no opt-in label). Configure $EnvFile, then explicitly enable native supervision."
        return
    }

    $action = New-ScheduledTaskAction -Execute 'conhost.exe' `
        -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`" -EnvFile `"$EnvFile`"" `
        -WorkingDirectory $InstallDir

    # A task that appeared during preparation is preserved too.
    if (Get-DispatchNativeTask -Name $Name -Root $InstallDir) {
        Invoke-DispatchSupervisorEnsure -Name $Name -EnvFile $EnvFile -Launcher $Launcher
        return
    }

    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
    $settings.Enabled = ($mode -eq 'serve' -or (Test-SupervisorLabelsConfigured -EnvFile $EnvFile))
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $taskLogon = if (Get-Command Get-DispatchWindowsTaskLogonType -ErrorAction SilentlyContinue) {
        Get-DispatchWindowsTaskLogonType
    } else { $null }
    if ($taskLogon -ceq 'S4U') {
        $trigger = @(
            (New-ScheduledTaskTrigger -AtStartup),
            (New-ScheduledTaskTrigger -AtLogOn)
        )
        $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType S4U -RunLevel Limited
    } else {
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $regOk = $false
    try {
        Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger `
            -Settings $settings -Principal $principal `
            -Description 'agent-dispatch -- embody spawn supervisor (labeled queued tasks -> host embody autopilots)' | Out-Null
        $regOk = $?
    } catch {
        $regOk = $false
    }
    if (-not $regOk) {
        $script:SupervisorReconcileFailed = $true
        $ErrorActionPreference = $prevEAP
        throw "$DisplayName explicit task registration failed; no alternate startup was installed"
    }

    if ($mode -eq 'serve' -or (Test-SupervisorLabelsConfigured -EnvFile $EnvFile)) {
        Invoke-DispatchSupervisorEnsure -Name $Name -EnvFile $EnvFile -Launcher $Launcher
        $enabled = Test-DispatchStartIntent -Kind supervisor -Name $Name
        if ($enabled) { $script:SupervisorReconciledNames[$Name] = $true }
        $ErrorActionPreference = $prevEAP
        if (-not $enabled -or -not $script:SupervisorReconciledNames[$Name]) {
            $script:SupervisorReconcileFailed = $true
            Write-Warn "$DisplayName task activation is unconfirmed"
        } elseif ($mode -eq 'serve') {
            Write-Ok "$DisplayName installed + started (Scheduled Task '$Name' -- MODE=serve: master registrar daemon)"
        } else {
            Write-Ok "$DisplayName installed + started (Scheduled Task '$Name')"
        }
    } else {
        # No opt-in label -> leave the task registered but DISABLED (inert), the
        # Windows analogue of an installed-but-not-enabled systemd unit.
        $ErrorActionPreference = $prevEAP
        Write-Ok "$DisplayName installed (INERT: no opt-in label; task disabled). To enable: set"
        Write-Step "AGENT_DISPATCH_SUPERVISE_LABELS in $EnvFile, then explicitly enable the native task:"
        Write-Step "Enable-ScheduledTask -TaskName $Name; Start-ScheduledTask -TaskName $Name"
    }
}

function Install-SupervisorTask {
    Assert-DispatchActions @('supervisor-reconcile')
    $schedulingPolicy = Get-DispatchSchedulingPolicy
    if ($env:OS -eq 'Windows_NT' -and
        ($schedulingPolicy.windows_scheduled_task -ne 'enabled' -or -not $schedulingPolicy.start_supervisor)) {
        if (($NoSupervisor -or $NoService) -and $schedulingPolicy.windows_scheduled_task -eq 'preserve') {
            Write-Skip 'Supervisor capability skipped; existing registrations preserved'
            return
        }
        if (-not (Test-Path $SupervisorProfileDir)) {
            New-Item -ItemType Directory -Force -Path $SupervisorProfileDir | Out-Null
        }
        $envFile = Write-SupervisorDefaultEnv
        $launcher = Write-SupervisorLauncher
        $instances = @(@{ Name = $SupervisorTaskName; EnvFile = $envFile })
        if ((Get-SupervisorMode -EnvFile $envFile) -ne 'serve' -or
            (-not $NoSupervisor -and -not $NoService -and
                -not (Test-DispatchStartIntent -Kind supervisor -Name $SupervisorTaskName))) {
            foreach ($profile in @(Get-SupervisorProfileFiles)) {
                $instances += @{ Name = (Get-SupervisorTaskName -ProfileName $profile.BaseName); EnvFile = $profile.FullName }
            }
        }
        if ($schedulingPolicy.windows_scheduled_task -eq 'absent') {
            $names = @($instances | ForEach-Object { $_.Name })
            if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
                $names += @(Get-ScheduledTask -ErrorAction Stop | Where-Object {
                    $_.TaskName -like "$SupervisorTaskName-*"
                } | ForEach-Object { $_.TaskName })
            }
            Remove-DispatchScheduledTaskOnly -Root $InstallDir -Coordinator $TaskName `
                -Supervisor $SupervisorTaskName -Names $names -Policy $schedulingPolicy
        }
        if (-not $NoSupervisor -and -not $NoService) {
            foreach ($instance in $instances) {
                Invoke-DispatchSupervisorEnsure -Name $instance.Name -EnvFile $instance.EnvFile -Launcher $launcher
            }
        }
        return
    }
    $script:SupervisorReconcileFailed = $false
    $script:SupervisorReconciledNames = @{}
    Invoke-SupervisorAudit -Event service-reconcile -Reason configured-supervisor-pass
    # Install only where the full coordinator lives (a client-only host has no
    # local coordinator for the supervisor to talk to). -NoSupervisor opts a full
    # host out; -NoService (client-only) skips it too. Remove stale primary and
    # profile tasks in either case so a host that became client-only stops supervising.
    if ($NoSupervisor -or $NoService) {
        $reason = if ($NoSupervisor) { 'explicit-no-supervisor' } else { 'explicit-client-only' }
        Invoke-SupervisorAudit -Event selection -Reason $reason -Name $SupervisorTaskName -Outcome skipped
        if ($env:OS -eq 'Windows_NT' -and $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1') {
            & $driverPython @driverArguments --remove-broker
            if ($LASTEXITCODE -ne 0) { throw 'Owned broker removal failed; runtimes preserved' }
        }
        Invoke-SupervisorAudit -Event service-reconcile -Reason sequence-complete -Name $SupervisorTaskName -Outcome $(if ($script:SupervisorReconcileFailed) { 'fail' } else { 'ok' })
        Write-Skip 'Embody supervisor skipped (client-only / -NoSupervisor)'
        return
    }
    if ($env:OS -ne 'Windows_NT') { return }
    if (-not (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)) {
        Invoke-SupervisorAudit -Event service-reconcile -Reason platform-unavailable -Outcome skipped
        throw 'Explicit supervisor scheduling requires ScheduledTasks registration support'
    }

    if (-not (Test-Path $SupervisorProfileDir)) {
        New-Item -ItemType Directory -Force -Path $SupervisorProfileDir | Out-Null
    }
    $envFile = Write-SupervisorDefaultEnv
    $launcher = Write-SupervisorLauncher

    Install-SupervisorTaskInstance -Name $SupervisorTaskName -EnvFile $envFile `
        -Launcher $launcher -DisplayName 'Embody supervisor'

    if ((Get-SupervisorMode -EnvFile $envFile) -eq 'serve') {
        # MODE=serve: the master daemon runs the legacy profiles itself
        # (--legacy-env), so the per-profile tasks are redundant and would
        # double-run -- retire them (their .env files stay; the daemon reads them).
        $master = Get-ScheduledTask -TaskName $SupervisorTaskName -ErrorAction SilentlyContinue
        if (-not $script:SupervisorReconciledNames[$SupervisorTaskName] -or $script:SupervisorReconcileFailed) {
            if (-not $master -or $master.State -ne 'Disabled') { $script:SupervisorReconcileFailed = $true }
            Invoke-SupervisorAudit -Event selection -Reason master-not-active -Name $SupervisorTaskName -EnvFile $envFile -Outcome skipped
            Write-Warn 'Master supervisor reconciliation is unconfirmed; preserving per-profile tasks'
            foreach ($profile in @(Get-SupervisorProfileFiles)) {
                $name = Get-SupervisorTaskName -ProfileName $profile.BaseName
                Invoke-SupervisorStart -Name $name -EnvFile $profile.FullName -Label "Embody supervisor profile '$($profile.BaseName)'"
            }
        } else { Write-Skip 'Existing profile registrations preserved; explicit absence owns retirement' }
    } else {
        foreach ($profile in @(Get-SupervisorProfileFiles)) {
            $name = Get-SupervisorTaskName -ProfileName $profile.BaseName
            Install-SupervisorTaskInstance -Name $name -EnvFile $profile.FullName `
                -Launcher $launcher -DisplayName "Embody supervisor profile '$($profile.BaseName)'"
        }
        Write-Skip 'Existing orphan registrations preserved; explicit absence owns retirement'
    }
    Invoke-SupervisorAudit -Event service-reconcile -Reason sequence-complete -Name $SupervisorTaskName -EnvFile $envFile -Outcome $(if ($script:SupervisorReconcileFailed) { 'fail' } else { 'ok' })
}

function Invoke-SupervisorStart {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$EnvFile,
        [Parameter(Mandatory)][string]$Label
    )
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if ($task -and $task.State -eq 'Disabled') {
        Invoke-SupervisorAudit -Event selection -Reason prior-native-disabled -Name $Name -EnvFile $EnvFile -Outcome skipped
        Write-Skip "$Label remains disabled; explicit native enablement is required"
        return
    }
    if ($task -and $task.State -ne 'Disabled') {
        Invoke-SupervisorTaskAction -Operation start -Name $Name -Reason lifecycle-start
        if ($script:SupervisorActionSucceeded) { Write-Ok "$Label started" }
        return
    }
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    $auto = Get-ItemProperty -Path $runKey -Name $Name -ErrorAction SilentlyContinue
    $launcher = Join-Path $InstallDir 'supervise-service.ps1'
    $mode = Get-SupervisorMode -EnvFile $EnvFile
    if ($auto -and (Test-Path $launcher) -and ($mode -eq 'serve' -or (Test-SupervisorLabelsConfigured -EnvFile $EnvFile))) {
        Install-SupervisorLogonAutostart -Name $Name -Launcher $launcher -EnvFile $EnvFile
    }
}

function Invoke-SupervisorsStart {
    Invoke-SupervisorStart -Name $SupervisorTaskName -EnvFile (Join-Path $InstallDir 'supervisor.env') -Label 'Embody supervisor'
    foreach ($profile in @(Get-SupervisorProfileFiles)) {
        $name = Get-SupervisorTaskName -ProfileName $profile.BaseName
        Invoke-SupervisorStart -Name $name -EnvFile $profile.FullName -Label "Embody supervisor profile '$($profile.BaseName)'"
    }
}

function Invoke-SupervisorsStop {
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) { return }
    $tasks = @()
    $primary = Get-ScheduledTask -TaskName $SupervisorTaskName -ErrorAction SilentlyContinue
    if ($primary) { $tasks += $primary }
    $tasks += @(Get-ScheduledTask -TaskName "$SupervisorTaskName-*" -ErrorAction SilentlyContinue)
    foreach ($task in $tasks) {
        Invoke-SupervisorTaskAction -Operation stop -Name $task.TaskName -Reason "lifecycle-$Action"
    }
}

function Write-SupervisorStatus {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$EnvFile,
        [Parameter(Mandatory)][string]$Label
    )
    $task = Get-DispatchNativeTask -Name $Name -Root $InstallDir
    if ($task) {
        if (Test-SupervisorLabelsConfigured -EnvFile $EnvFile) {
            Write-Ok "$Label task: $Name $($task.State)"
        } else {
            Write-Ok "$Label task: $Name $($task.State) (INERT: no opt-in label set)"
        }
    } else {
        $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        $auto = Get-ItemProperty -Path $runKey -Name $Name -ErrorAction SilentlyContinue
        if ($auto) {
            if (Test-SupervisorLabelsConfigured -EnvFile $EnvFile) {
                Write-Ok "${Label}: $Name interactive logon auto-start (HKCU Run)"
            } else {
                Write-Ok "${Label}: $Name interactive logon auto-start (HKCU Run -- INERT: no opt-in label set)"
            }
        } else {
            Write-Skip "No $Label task: $Name"
        }
    }
}

function Write-SupervisorsStatus {
    Write-SupervisorStatus -Name $SupervisorTaskName -EnvFile (Join-Path $InstallDir 'supervisor.env') -Label 'Embody supervisor'
    foreach ($profile in @(Get-SupervisorProfileFiles)) {
        $name = Get-SupervisorTaskName -ProfileName $profile.BaseName
        Write-SupervisorStatus -Name $name -EnvFile $profile.FullName -Label "Embody supervisor profile '$($profile.BaseName)'"
    }
}

# -- Port reservation (Windows) ---------------------------------------------

function Test-Elevated {
    # True when the current process holds the Administrators role. Windows-only.
    if ($env:OS -ne 'Windows_NT') { return $false }
    try {
        $id = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object System.Security.Principal.WindowsPrincipal($id)
        return $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

# -- Coordinator port reservation: RETIRED (durable-service-transport Stage D) --
# The netsh 9847 excludedportrange reservation (Test-PortExcluded / Add-PortReservation)
# existed only to stop the Windows dynamic-port allocator from stealing the FIXED
# coordinator port (#2818). Stage C flipped the coordinator to an OS-assigned dynamic
# port advertised via the rendezvous file, so there is no fixed port to protect and the
# reservation is retired. Any leftover live 9847 exclusion is harmless (it only keeps
# 9847 out of the ephemeral pool) and can be cleared elevated:
#   netsh int ipv4 delete excludedportrange protocol=tcp startport=9847 numberofports=1

# -- Coordinator firewall (Windows, NAT mode only) --------------------------

function Remove-CoordinatorFirewallRule {
    # #640: agent-dispatch exposes NO firewall ports. Machines reach a remote
    # coordinator over SSH or a central tunnel-broker, and the coordinator binds
    # loopback; even the local WSL guest reaches the host over loopback/SSH. So no
    # inbound rule is ever added. Proactively sweep any rule a prior version left
    # (idempotent; needs elevation to remove -- degrades to a logged skip).
    if ($env:OS -ne 'Windows_NT') { return }
    if (-not (Get-Command Get-NetFirewallRule -ErrorAction SilentlyContinue)) { return }
    $ruleName = 'agent-dispatch coordinator (WSL)'
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if (-not $existing) { return }
    if (-not (Test-Elevated)) {
        Write-Skip "Legacy coordinator firewall rule present -- needs elevation to remove (agent-dispatch no longer uses firewall ports; #640)"
        return
    }
    $existing | Remove-NetFirewallRule -ErrorAction SilentlyContinue
    Write-Step "Removed legacy coordinator firewall rule (agent-dispatch uses no exposed ports; #640)"
}

# -- Actions ----------------------------------------------------------------

function Invoke-Stamp {
    # Fast base install (#1393, snapshot slot model): copy the payload SOURCE
    # into a per-version snapshot under ~/.agent-dispatch/snapshots/<ver>/, record
    # markers, and deploy the self-provisioning binstub -- deferring the heavy venv
    # build (and the coordinator/supervisor service install) to the binstub's
    # first use. No venv, no uv; fits a sessionStart grace window and NEVER holds
    # the marketplace payload open (it copies from the already self-staged
    # $PluginDir, freeing the singleton immediately). Shares its copy logic with
    # New-PluginBuildSnapshot (Install-Runtime's own build-isolation snapshot).
    Write-Step 'agent-dispatch stamp; runtime deferred to first use'
    if (-not $SrcVersion) { Write-Fail 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    # Snapshot build happens with NO global lock held: New-PluginBuildSnapshot
    # takes its OWN version-scoped lock (keyed $InstallDir+$SrcVersion)
    # entirely internally, acquiring and releasing it before this function
    # ever touches the global lock below. This ordering is deliberate, not
    # incidental: Install-Runtime holds that SAME version-scoped lock as a
    # wide OUTER scope spanning its full build+install+activate span, and
    # (via Invoke-VersionedActivate) acquires the global, $InstallDir-only
    # lock NESTED inside it for a short version-ordering check. If this
    # function instead held the global lock OUTER and let
    # New-PluginBuildSnapshot acquire the version-scoped lock NESTED inside
    # it -- the previous shape here, and the exact opposite nesting order --
    # a concurrent `stamp` and `install` for the same version could deadlock:
    # stamp holding global and waiting on version, install holding version
    # and waiting on global. Keeping the two acquisitions here strictly
    # SEQUENTIAL (never nested) makes that AB-BA cycle impossible, regardless
    # of which lock Install-Runtime nests inside the other.
    $snapDir = New-PluginBuildSnapshot -PluginDir $PluginDir -InstallDir $InstallDir -Version $SrcVersion -ForStamp

    # Hold ONE lock across the version-ordering guard AND both marker writes
    # (not narrower, independent acquisitions for each): two overlapping
    # stamps for DIFFERENT versions could otherwise each pass the guard, then
    # race the writes below -- an older, slower invocation could publish its
    # markers AFTER a newer one already finished, pointing
    # payload-dir/stamped-version at stale content, or leaving the two
    # markers naming different versions.
    $stampMutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -TimeoutSeconds $script:GlobalActivationLockTimeoutSeconds
    try {
        Assert-SourceRuntime
        # Version-ordering guard, UNDER this same lock: the mutex only
        # serializes overlapping writes, it does not guarantee ARRIVAL
        # order. A delayed/preempted older-version invocation could still
        # acquire this lock AFTER a newer one already published, and
        # (without this check) would unconditionally overwrite both
        # markers with its own stale version. Compare against whatever
        # stamped-version is CURRENTLY on disk (read inside the lock, so
        # this observes the true latest publish) and skip rather than
        # downgrade, mirroring Invoke-DowngradeGuard's own
        # -Force/AGENT_DISPATCH_ALLOW_DOWNGRADE override for a deliberate
        # rollback.
        $stampedVersionMarker = Join-Path $InstallDir 'stamped-version'
        $currentStamped = if (Test-Path $stampedVersionMarker) {
            (Get-Content -LiteralPath $stampedVersionMarker -Raw -ErrorAction SilentlyContinue).Trim()
        } else { $null }
        # A direct install/update advances `current-version` (via
        # Invoke-VersionedActivate) WITHOUT ever touching `stamped-version`
        # -- the stamped-version check above only catches a delayed stamp
        # racing another STAMP, not one racing a real install/update that
        # has since activated a newer build. Check BOTH authorities (still
        # under this same lock, so this reads the true latest of each) and
        # skip if the source is older than EITHER one.
        #
        # Read `current-version` DIRECTLY as a plain marker file rather than
        # via Get-VersionedCurrent: that helper resolves an interpreter from
        # $LinkPython/$VenvPython, both of which point at THIS invocation's
        # OWN source-version slot -- a `stamp` deliberately has no
        # provisioned slot yet (that's the whole point of deferring the
        # build), so Get-VersionedCurrent would silently return empty here
        # even when a newer direct install HAS published current-version,
        # defeating this exact guard for the realistic stamp scenario it
        # exists to protect. The marker is a plain atomically-written text
        # file (versioned_runtime.py's own CURRENT_VERSION_FILE) -- reading
        # it needs no interpreter at all.
        $currentVersionMarker = Join-Path $InstallDir 'current-version'
        $currentActive = if (Test-Path $currentVersionMarker) {
            (Get-Content -LiteralPath $currentVersionMarker -Raw -ErrorAction SilentlyContinue).Trim()
        } else { $null }
        if ($currentActive -and (Test-VersionLt -A $SrcVersion -B $currentActive) -and -not $Force) {
            Write-Skip "Not publishing: source $SrcVersion is older than already-active $currentActive (a newer install/update activated first; -Force to override)"
            return
        }
        if ($currentStamped -and (Test-VersionLt -A $SrcVersion -B $currentStamped) -and -not $Force) {
            Write-Skip "Not publishing: source $SrcVersion is older than already-stamped $currentStamped (a newer stamp arrived first; -Force to override)"
            return
        }
        # Snapshot creation and marker publication take separate locks to avoid
        # AB-BA deadlock. A newer same-version local candidate may have won
        # while this invocation waited for the publication lock.
        $candidateMarker = Join-Path $InstallDir "stamp-candidate-$SrcVersion"
        if ((Test-Path -LiteralPath $candidateMarker) -and
            (Get-SourceKind -PluginPath $PluginDir) -ne 'marketplace' -and
            [IO.File]::ReadAllText($candidateMarker) -cne $snapDir) {
            Write-Skip 'Not publishing: a newer same-version local snapshot candidate superseded this stamp'
            return
        }
        # Publish-FileAtomically guards the binstub's self-provisioning read
        # (which never takes this mutex) against observing a torn,
        # partially-written marker file.
        Assert-DispatchActions @('runtime-activation')
        if ($script:SourceRuntimeIdentity) {
            Publish-SourceRedirects -Snapshot $snapDir
        } else {
            Publish-FileAtomically -Path (Join-Path $InstallDir 'payload-dir') -Content $snapDir -Encoding $utf8NoBom
            Publish-FileAtomically -Path $stampedVersionMarker -Content $SrcVersion -Encoding $utf8NoBom
        }
        Write-Ok "Snapshot: $snapDir"
        # Deployed INSIDE the lock (mirrors agent-machines' own stamp,
        # plugins/agent-machines/scripts/init.ps1:2061-2065): otherwise an
        # older, delayed invocation could resume AFTER a newer one already
        # published AND deployed, then overwrite the resolver/binstub files
        # from its own (older) $PSScriptRoot -- pairing fresh markers with a
        # stale launcher surface, the exact same ordering hazard the
        # version guard above exists to prevent for the markers themselves.
        Deploy-SelfProvisioningBinstub
        Write-Ok 'Stamped: agent-dispatch binstub on PATH; runtime provisions on first use.'
    } finally {
        [void]$stampMutex.ReleaseMutex()
        $stampMutex.Dispose()
    }
}


function Invoke-Install {
    Write-Step 'agent-dispatch install'
    Install-Runtime
    if (Test-ActivationSupersededNow) {
        # A concurrent, newer install already activated -- either caught at
        # Install-Runtime's own return, or only now via the LIVE re-check
        # (see Test-ActivationSupersededNow's own docstring: this invocation
        # could have WON its own activation and only been overtaken
        # afterward). Install-CoordinatorTask/Install-SupervisorTask are
        # themselves version-agnostic (they register generic, marker-
        # resolving launchers), but Confirm-CoordinatorRunning compares the
        # running coordinator's reported version against THIS invocation's
        # own (older, losing) $VenvPython build -- proceeding would
        # misreport a perfectly healthy, already-newer coordinator as
        # serving a stale build. Nothing else to do for this invocation.
        Write-Skip 'agent-dispatch install (superseded by a newer concurrent build)'
        return
    }
    Install-CoordinatorTask
    Remove-CoordinatorFirewallRule
    Install-SupervisorTask
    if (-not $NoService -and (Test-DispatchStartIntent -Kind coordinator -Name $TaskName)) { Confirm-CoordinatorRunning }
    Invoke-SupervisorAudit -Event installer-reconcile -Reason invocation-returned -Outcome ok
    Write-Ok 'agent-dispatch install'
}

function Test-CoordinatorRouted {
    <# True when a live coordinator has published the zdd routing table (i.e. it is
       a Thread-B build with a /drain seam that can be gracefully cut over). A
       pre-Thread-B coordinator serves the rendezvous endpoint but has no routing
       entry and no /drain -- it must be stop-and-swapped once (invariant #2). #>
    $py = if (Test-Path $VenvPython) { $VenvPython } elseif (Test-Path $LinkPython) { $LinkPython } else { $null }
    if (-not $py) { return $false }
    & $py -c 'import sys; from zdd.routing import read_active_endpoint; from agent_dispatch.config import routing_dir; sys.exit(0 if read_active_endpoint(routing_dir()) else 1)' 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Invoke-CoordinatorCutover {
    <# Graceful installer-driven cutover (Thread B; docs/patterns/graceful-daemon-cutover.md).
       Runs the zdd cutover IN-PROCESS from the freshly-built NEW slot python:
       spawn the new coordinator PASSIVE on a fresh port -> health-gate -> flip the
       routing table -> drain the OLD coordinator at the safe point (between task
       claims) -> retire it. In-flight task workers are never killed; they outlive
       the swap and re-adopt the new coordinator via the durable queue DB +
       routing table. The supervisor service is reconciled separately after the
       coordinator cutover so stale wrapper/master/child generations cannot keep
       autonomous units alive.
       Returns $true when the cutover brought up the new coordinator (so the
       caller skips a normal task-start), $false to fall back to a normal start. #>
    Assert-DispatchActions @('coordinator-replacement')
    $py = if (Test-Path $VenvPython) { $VenvPython } elseif (Test-Path $LinkPython) { $LinkPython } else { $null }
    if (-not $py) { return $false }
    Write-Step 'Graceful cutover: standing the new coordinator up beside the old, then flipping routing...'
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $out = if ($RequireGracefulCutover) {
        & $py -m agent_dispatch _cutover --json | Out-String
    } else {
        & $py -m agent_dispatch _cutover --json 2>&1 | Out-String
    }
    $rc = $LASTEXITCODE
    $ErrorActionPreference = $prevEAP
    if ($rc -eq 3) {
        $refusal = [InvalidOperationException]::new(
            "[agent-dispatch] coordinator-replacement inhibited during cutover; runtime selection may already have changed. No restart fallback attempted. $($out.Trim())")
        $refusal.Data['AgentDispatch.ActionPolicyRefusal'] = $true
        throw $refusal
    }
    $ok = $false
    try {
        $jsonLine = if ($RequireGracefulCutover) { $out } else {
            ($out -split "`n" | Where-Object { $_.Trim().StartsWith('{') } | Select-Object -Last 1)
        }
        if ($jsonLine) {
            $decoded = ConvertFrom-Json $jsonLine
            $value = $decoded.ok
            $ok = if ($RequireGracefulCutover) {
                $jsonLine.TrimStart().StartsWith('{') -and
                $decoded -is [PSCustomObject] -and $value -is [bool] -and $value
            } else { [bool]$value }
        }
    } catch { $ok = $false }
    if (($RequireGracefulCutover -and $ok -and $rc -eq 0) -or
        (-not $RequireGracefulCutover -and ($ok -or $rc -eq 0))) {
        Invoke-SupervisorAudit -Event coordinator-cutover -Reason coordinator-cutover-returned -Outcome ok
        Write-Ok 'Coordinator cut over to the new build (no in-flight work killed; supervisor/workers re-adopt via the queue DB + routing table)'
        return $true
    }
    if ($RequireGracefulCutover) {
        Write-Warn 'Required graceful cutover was not confirmed'
    } else {
        Write-Warn 'Graceful cutover did not complete -- falling back to a normal restart'
    }
    if ($out.Trim()) { Write-Step ($out.Trim()) }
    return $false
}

function Invoke-Update {
    Write-Step 'agent-dispatch update'
    # Mark the live-service update lifecycle as in-progress (ce#5066) so a
    # local liveness watchdog never force-restarts a daemon that is
    # legitimately, briefly mid-cutover. try/finally (not a trap, which
    # PowerShell only fires for terminating errors) covers every exit path.
    Write-UpdateMarker
    try {
    Invoke-DowngradeGuard
    Install-Runtime
    if (Test-ActivationSupersededNow) {
        # This invocation's own build lost the cross-version activation race
        # -- either caught immediately inside Install-Runtime, or only
        # discovered HERE via the LIVE re-check (this invocation could have
        # WON its own activation and released the lock, only for a newer
        # version to activate before reaching this exact point -- see
        # Test-ActivationSupersededNow's own docstring for why a one-time
        # snapshot right after activation is not sufficient). The cutover
        # logic below spawns the new coordinator from THIS invocation's own
        # $VenvPython/$LinkPython -- proceeding would cut the ALREADY-newer,
        # already-active coordinator OVER to this invocation's older build,
        # a silent rollback. Nothing to update: the newer build's own update
        # already did (or will do) the real cutover.
        Write-Skip 'Update superseded by a newer concurrent build that already activated -- skipping coordinator cutover/task refresh for this invocation'
        return
    }
    # Thread B (graceful daemon cutover): a version update must NEVER kill
    # in-flight, non-resumable work. Install-Runtime built + activated the new
    # slot WITHOUT stopping the running daemon; now, if a live coordinator is
    # serving the old slot, stand the new slot up passive, flip the routing table,
    # drain the old coordinator at its safe cutover point (between task claims),
    # and retire it -- in-process, automatic, no operator step. Spawned task
    # workers outlive the coordinator swap. Supervisor readiness is independent
    # of schedule reconciliation; no generation-wide worker sweep precedes it.
    if (-not $NoService -and (Test-DispatchStartIntent -Kind coordinator -Name $TaskName)) {
        $didCutover = $false
        # Hold the SAME global (version-independent) lock
        # Invoke-VersionedActivate itself uses to publish current-version,
        # across the ENTIRE coordinator reconciliation sequence below -- the
        # live re-check, the cutover attempt itself, AND the task
        # reconciliation that follows (the boot-task refresh below, the
        # fallback Confirm-CoordinatorRunning start) -- not merely through
        # Invoke-CoordinatorCutover. Releasing it any earlier still leaves a
        # race: once this invocation's own cutover attempt returns (with
        # $didCutover possibly still $false), a NEWER invocation could
        # activate and complete its OWN cutover in the gap before this one
        # reaches the boot-task refresh below -- whose existing-task path
        # stops and restarts the task, potentially disrupting or
        # duplicating the coordinator the newer cutover just promoted. A
        # newer invocation's own Invoke-VersionedActivate call (needing
        # this identical lock) cannot even start publishing its activation
        # until this invocation's ENTIRE reconciliation sequence has
        # finished and
        # released it -- closing the window rather than merely narrowing
        # it. -TimeoutSeconds uses the shared floor every caller of this
        # identical mutex must honor (see $script:GlobalActivationLockTimeoutSeconds's
        # own docstring): a real Invoke-CoordinatorCutover call can legitimately
        # hold it for up to ~420s.
        $cutoverMutex = Enter-PluginSnapshotLock -InstallDir $InstallDir -TimeoutSeconds $script:GlobalActivationLockTimeoutSeconds
        try {
            if (Test-ActivationSupersededNow) {
                Write-Skip 'Update superseded by a newer concurrent build that already activated -- skipping coordinator cutover/task refresh for this invocation'
                return
            }
            if (Test-CoordinatorHealthy) {
                if (Test-CoordinatorRouted) {
                    # A Thread-B coordinator (routed, /drain seam) -> graceful cutover.
                    $didCutover = Invoke-CoordinatorCutover
                } else {
                    if ($RequireGracefulCutover) {
                        throw 'Required graceful cutover needs a routed coordinator; no process stop attempted. Runtime selection may already have changed.'
                    }
                    # Pre-Thread-B coordinator (unrouted, no /drain): one-time
                    # stop-and-swap (invariant #2 fallback). Every future update from a
                    # Thread-B build is graceful. The supervisor is left running.
                    Write-Skip 'Unrouted incumbent retained; the existing deploy owner establishes incoming readiness'
                }
            }
            if ($RequireGracefulCutover -and -not $didCutover) {
                throw 'Required graceful cutover was not confirmed; runtime selection may already have changed. No restart or supervisor reconciliation attempted.'
            }
            Remove-CoordinatorFirewallRule
            # Refresh the boot task definition either way; -NoStart avoids launching a
            # SECOND coordinator when the cutover already brought the new one up.
            Install-CoordinatorTask -NoStart:$didCutover
            if (-not (Get-Variable PreserveSupervisors -ValueOnly -ErrorAction SilentlyContinue)) {
                Install-SupervisorTask
            } else {
                Write-Skip 'Supervisor reconciliation and runtime collection explicitly preserved'
            }
            if (-not $didCutover) { Confirm-CoordinatorRunning }
        } finally {
            [void]$cutoverMutex.ReleaseMutex()
            $cutoverMutex.Dispose()
        }
    } else {
        Install-CoordinatorTask
        Install-SupervisorTask
    }
    Invoke-SupervisorAudit -Event installer-reconcile -Reason invocation-returned -Outcome ok
    Write-Ok 'agent-dispatch update'
    } finally {
        Clear-UpdateMarker
    }
}

function Invoke-Start {
    # Mark the live-service start lifecycle as in-progress (ce#5066).
    Write-UpdateMarker
    try {
    if (-not $NoService) { Invoke-DispatchCoordinatorEnsure }
    if (-not $NoSupervisor -and -not $NoService) {
        $launcher = Join-Path $InstallDir 'supervise-service.ps1'
        $primary = Join-Path $InstallDir 'supervisor.env'
        $instances = @(@{ Name = $SupervisorTaskName; EnvFile = $primary })
        if ((Get-SupervisorMode -EnvFile $primary) -ne 'serve' -or
            -not (Test-DispatchStartIntent -Kind supervisor -Name $SupervisorTaskName)) {
            $instances += @(Get-SupervisorProfileFiles | ForEach-Object {
                @{ Name = (Get-SupervisorTaskName -ProfileName $_.BaseName); EnvFile = $_.FullName }
            })
        }
        foreach ($instance in $instances) {
            Invoke-DispatchSupervisorEnsure -Name $instance.Name -EnvFile $instance.EnvFile -Launcher $launcher
        }
    }
    } finally {
        Clear-UpdateMarker
    }
}

function Invoke-Stop {
    # Supervisor first (it spawns work), then the coordinator. Stop the Scheduled
    # Task AND terminate the detached process -- Stop-ScheduledTask alone leaves the
    # `conhost --headless`-detached python alive (#3602).
    Invoke-SupervisorsStop
    $killedSup = Retire-SupervisorProcesses
    if ($killedSup -gt 0) { Write-Ok "Embody supervisor stopped ($killedSup process(es))" }

    if ((Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) -and
        (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    $killedCoord = Stop-DispatchProcess -Subcommand serve
    if ($killedCoord -gt 0) {
        Write-Ok "Coordinator stopped ($killedCoord process(es) terminated; rendezvous cleared)"
    } else {
        Write-Skip 'No running coordinator process found'
    }
}

function Invoke-Status {
    Write-Host ''; Write-Host '=== agent-dispatch status ===' -ForegroundColor Cyan
    $manifestPath = Join-Path $InstallDir 'deploy-manifest.json'
    if (Test-Path $manifestPath) {
        try {
            $m = Get-Content $manifestPath -Raw | ConvertFrom-Json
            Write-Ok "Deployed: $($m.source.version) (source: $($m.source.kind))"
        } catch { Write-Skip 'Deploy manifest unreadable' }
    } else {
        Write-Skip 'No deploy manifest -- not installed?'
    }
    Write-Ok "Service mode: $(Get-ServiceMode)"
    $task = Get-DispatchNativeTask -Name $TaskName -Root $InstallDir
    if ($task) {
        Write-Ok "Coordinator task: $($task.State)"
    } else {
        $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        $auto = Get-ItemProperty -Path $runKey -Name $TaskName -ErrorAction SilentlyContinue
        if ($auto) {
            Write-Ok 'Coordinator: interactive logon auto-start (HKCU Run; no boot task)'
        } else {
            Write-Skip 'No coordinator Scheduled Task (user-mode capability is independent)'
        }
    }
    Write-SupervisorsStatus
}

function Invoke-Uninstall {
    Write-Host ''; Write-Host '=== agent-dispatch uninstall ===' -ForegroundColor Cyan
    if ($DryRun) { Write-Host '(dry run -- nothing will be changed)' -ForegroundColor Yellow }
    Write-Host ''
    . (Join-Path $PSScriptRoot 'uninstall-runtime.ps1')

    function Get-DispatchUninstallProcesses {
        Invoke-FiniteRuntimeUninstall -InstallRoot $InstallDir -Check
        if ('..' -in ($InstallDir -split '[\\/]')) { throw 'Refusing traversal in uninstall root' }
        $root = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
        if ($root -eq [IO.Path]::GetPathRoot($root).TrimEnd('\', '/') -or
            $root -eq [IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\', '/')) {
            throw 'Refusing uninstall of a filesystem or home root'
        }
        $ancestor = $root
        while ($ancestor) {
            $item = Get-Item -LiteralPath $ancestor -Force -ErrorAction Stop
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Refusing linked uninstall root' }
            $ancestor = Split-Path -Parent $ancestor
        }
        $manifest = Join-Path $root 'deploy-manifest.json'
        if (Test-Path -LiteralPath $manifest) {
            $item = Get-Item -LiteralPath $manifest -Force -ErrorAction Stop
            if ($item.Attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
                throw 'Refusing linked or non-file Dispatch deploy manifest'
            }
            $record = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json -ErrorAction Stop
            if ($record.service -ne 'agent-dispatch' -or $record.source.plugin -ne 'agent-dispatch') {
                throw 'Refusing foreign Dispatch deploy manifest'
            }
        }
        $tasks = @(Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) +
            @(Get-ScheduledTask -TaskName $SupervisorTaskName -ErrorAction SilentlyContinue) +
            @(Get-ScheduledTask -TaskName "$SupervisorTaskName-*" -ErrorAction SilentlyContinue)
        foreach ($task in $tasks) {
            $launcher = if ($task.TaskName -eq $TaskName) { 'serve-service.ps1' } else { 'supervise-service.ps1' }
            if (@($task.Actions).Count -ne 1) { throw 'Refusing ambiguous Dispatch task actions' }
            foreach ($taskAction in $task.Actions) {
                if ((Split-Path -Leaf ([string]$taskAction.Execute)) -notin @('conhost.exe', 'pwsh.exe', 'powershell.exe') -or
                    -not ([string]$taskAction.Arguments).Contains((Join-Path $root $launcher))) {
                    throw "Refusing foreign Dispatch scheduled task: $($task.TaskName)"
                }
                $autoruns = Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -ErrorAction SilentlyContinue
                if ($autoruns) {
                    foreach ($entry in $autoruns.PSObject.Properties) {
                        if ($entry.Name -eq $TaskName -or $entry.Name -eq $SupervisorTaskName -or $entry.Name -like "$SupervisorTaskName-*") {
                            $launcher = if ($entry.Name -eq $TaskName) { 'serve-service.ps1' } else { 'supervise-service.ps1' }
                            if (-not ([string]$entry.Value).Contains((Join-Path $root $launcher))) {
                                throw 'Refusing foreign Dispatch autorun binding'
                            }
                        }
                    }
                }
            }
        }
        $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop)
        $owned = @()
        foreach ($row in $rows) {
            if (-not $row.ExecutablePath -or -not ([string]$row.ExecutablePath).StartsWith(
                    $root + '\', [StringComparison]::OrdinalIgnoreCase)) { continue }
            $controller = [string]$row.CommandLine -match '(?i)(?:^|\s)-m\s+agent_dispatch\s+(?:--local\s+)?(?:serve|supervise(?:\s+serve)?)(?:\s|$)'
            $registrar = [string]$row.CommandLine -match '(?i)(?:^|\s)-m\s+agent_dispatch\s+(?:emitter|schedule|webhook)\s+(?:serve\s+)?'
            $ownedSpec = ([string]$row.CommandLine).IndexOf(
                (Join-Path $root 'run\supervisor\'), [StringComparison]::OrdinalIgnoreCase) -ge 0
            if (-not $controller -and -not ($registrar -and $ownedSpec)) {
                throw "Runtime still in use by an unclassified process (pid=$($row.ProcessId))"
            }
            $owner = Invoke-CimMethod -InputObject $row -MethodName GetOwnerSid -ErrorAction Stop
            if ($owner.ReturnValue -ne 0 -or $owner.Sid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {
                throw 'Dispatch daemon user ownership cannot be validated'
            }
            $owned += $row
        }
        $ownedIds = @($owned | ForEach-Object { [int]$_.ProcessId })
        foreach ($row in $rows) {
            if ([int]$row.ParentProcessId -in $ownedIds -and [int]$row.ProcessId -notin $ownedIds) {
                throw "Dispatch still owns a live worker/transport (pid=$($row.ProcessId)); refusing uninstall"
            }
        }
        $endpoint = Join-Path $root 'run\endpoint.json'
        if (Test-Path -LiteralPath $endpoint) {
            $record = Get-Content -LiteralPath $endpoint -Raw | ConvertFrom-Json -ErrorAction Stop
            if ($record.pid -and @($rows | Where-Object { $_.ProcessId -eq [int]$record.pid }).Count -and
                [int]$record.pid -notin $ownedIds) { throw 'Dispatch endpoint names a foreign process' }
        }
        return $owned
    }

    $ownedProcesses = @(Get-DispatchUninstallProcesses)
    if ($DryRun) {
        Write-Host '[dry-run] would stop supervisors + retire supervisor processes'
        if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
            $supervisorTasks = @(Get-ScheduledTask -TaskName $SupervisorTaskName -ErrorAction SilentlyContinue) +
                @(Get-ScheduledTask -TaskName "$SupervisorTaskName-*" -ErrorAction SilentlyContinue)
            foreach ($t in $supervisorTasks) { Write-Host "[dry-run] would remove supervisor task: $($t.TaskName)" }
        }
        $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        if (Get-ItemProperty -Path $runKey -Name $SupervisorTaskName -ErrorAction SilentlyContinue) {
            Write-Host "[dry-run] would remove supervisor autostart (HKCU Run): $SupervisorTaskName"
        }
    } else {
        Invoke-SupervisorsStop
        foreach ($row in $ownedProcesses) {
            $now = Get-CimInstance Win32_Process -Filter "ProcessId=$($row.ProcessId)" -ErrorAction Stop
            if ($now -and ($now.CreationDate -ne $row.CreationDate -or $now.CommandLine -cne $row.CommandLine)) {
                throw 'Dispatch process identity changed; refusing uninstall'
            }
            if ($now) {
                Stop-Process -Id $row.ProcessId -ErrorAction Stop
                Wait-Process -Id $row.ProcessId -Timeout 15 -ErrorAction SilentlyContinue
                $remaining = Get-CimInstance Win32_Process -Filter "ProcessId=$($row.ProcessId)" -ErrorAction Stop
                if ($remaining -and $remaining.CreationDate -eq $row.CreationDate) {
                    throw 'Owned Dispatch daemon did not stop'
                }
            }
        }
        if ($env:OS -eq 'Windows_NT' -and $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1') {
            & $driverPython @driverArguments --remove-broker
            if ($LASTEXITCODE -ne 0) { throw 'Owned runtime broker removal failed; runtimes preserved' }
        }
        Remove-AllSupervisorTasks
        Write-Ok 'Embody supervisor tasks removed'
    }

    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        if ($DryRun) {
            Write-Host "[dry-run] would remove scheduled task: $TaskName"
        } else {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
            Write-Ok 'Coordinator task removed'
        }
    }

    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    if (Get-ItemProperty -Path $runKey -Name $TaskName -ErrorAction SilentlyContinue) {
        if ($DryRun) {
            Write-Host "[dry-run] would remove coordinator logon auto-start (HKCU Run): $TaskName"
        } elseif (Remove-CoordinatorAutostart) {
            Write-Ok 'Coordinator logon auto-start (HKCU Run) removed'
        }
    }

    if (Get-Command Get-NetFirewallRule -ErrorAction SilentlyContinue) {
        $fwRule = 'agent-dispatch coordinator (WSL)'
        if (Get-NetFirewallRule -DisplayName $fwRule -ErrorAction SilentlyContinue) {
            if ($DryRun) {
                Write-Host "[dry-run] would remove firewall rule: $fwRule"
            } else {
                Remove-NetFirewallRule -DisplayName $fwRule -ErrorAction SilentlyContinue
                Write-Ok 'Coordinator firewall rule removed'
            }
        }
    }

    function Remove-DispatchRuntimeCode {
        if ($DryRun) {
            Write-Host "[dry-run] would remove owned runtime code at: $InstallDir"
            return
        }
        Invoke-FiniteRuntimeUninstall -InstallRoot $InstallDir
    }

    function Remove-DispatchHelperFiles {
        param([string]$Directory, [string[]]$Names)
        $ancestor = $Directory
        while ($ancestor -and $ancestor -ne $InstallDir) {
            $item = Get-Item -LiteralPath $ancestor -Force -ErrorAction Stop
            if (-not $item.PSIsContainer -or $item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Refusing linked or non-directory runtime helpers'
            }
            $ancestor = Split-Path -Parent $ancestor
        }
        foreach ($name in $Names) {
            $path = Join-Path $Directory $name
            if (-not (Test-Path -LiteralPath $path)) { continue }
            $item = Get-Item -LiteralPath $path -Force -ErrorAction Stop
            if ($item.Attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
                throw "Refusing linked or non-file runtime helper: $path"
            }
        }
        foreach ($name in $Names) {
            $path = Join-Path $Directory $name
            if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force -ErrorAction Stop }
        }
    }

    if ($Purge) {
        if (Test-Path $InstallDir) {
            if ($DryRun) { Write-Host "[dry-run] would PURGE (config + DB): $InstallDir" }
            else {
                Invoke-FiniteRuntimeUninstall -InstallRoot $InstallDir
                Remove-InstallRuntimeContent -InstallRoot $InstallDir
                Write-Ok "Runtime purged: $InstallDir (config + DB deleted; coordination retained)"
            }
        }
    } else {
        Remove-DispatchRuntimeCode
        if ($DryRun) {
            Write-Host "[dry-run] config + DB at $InstallDir would be kept (-Purge to delete)"
        } else {
            Write-Ok 'Venv removed (config + DB kept; -Purge to delete)'
        }
    }
    if ($DryRun) { Write-Host 'agent-dispatch uninstall dry run complete -- nothing was changed' -ForegroundColor Yellow }
}

$script:InstallerLifecycleAction = ''
$script:InstallerLifecycleOutcome = 'fail'
$installerActionRefusal = $null
try {
$ScriptDir = $PSScriptRoot
. (Join-Path $PSScriptRoot 'source-runtime.ps1')
$PackageVersion = $SrcVersion
$script:SourceRuntimeIdentity = $null
if ($Action -eq 'restore') {
    Assert-InstallActions
    $restorePython = Get-BootstrapPython
    if (-not $restorePython) { throw 'Retained restoration requires a bootstrap Python interpreter' }
    # Recursion control only; the parent helper owns the real retention lease.
    if (-not $env:_AGENT_DISPATCH_RESTORE_OWNER) {
        $nativeError = ''
        $result = Invoke-Hidden -FilePath $restorePython -ArgList @(
            '-I', '-B', (Join-Path $ScriptDir 'retained_runtime.py'), 'restore',
            '--root', $InstallDir, '--record', $RetainedRuntime, '--shell', 'ps1',
            '--shell-executable', (Get-Process -Id $PID).Path,
            '--expected-record-sha256', $RetainedRuntimeSha256
        ) -ErrorOutput ([ref]$nativeError)
        $restoreExit = $LASTEXITCODE
        if ($result) { [Console]::Out.Write($result) }
        if ($nativeError) { [Console]::Error.Write($nativeError) }
        exit $restoreExit
    }
    Remove-Item Env:\_AGENT_DISPATCH_RESTORE_OWNER
    $nativeError = ''
    $restored = Invoke-Hidden -FilePath $restorePython -ArgList @(
        '-I', '-B', (Join-Path $ScriptDir 'retained_runtime.py'), 'inspect',
        '--root', $InstallDir, '--record', $RetainedRuntime,
        '--expected-record-sha256', $RetainedRuntimeSha256
    ) -ErrorOutput ([ref]$nativeError)
    if ($LASTEXITCODE -ne 0) { throw "Retained runtime validation failed: $restored$nativeError" }
    $restored = $restored | ConvertFrom-Json
    $SrcVersion = $restored.version
    $PluginDir = $restored.payload
    $PkgSrcDir = Join-Path $PluginDir 'src/agent_dispatch'
    $VenvDir = $restored.slot
    $VenvPython = if ($env:OS -eq 'Windows_NT') {
        Join-Path $VenvDir 'Scripts/python.exe'
    } else { Join-Path $VenvDir 'bin/python' }
    $LinkPython = $VenvPython
    $PackageVersion = $SrcVersion
    $Force = $true
    $RequireGracefulCutover = $true
    $Action = 'update'
}

function Write-InstallerLifecycle {
    param([string]$Outcome)

    $savedExit = Get-Variable LASTEXITCODE -Scope Global -ValueOnly -ErrorAction SilentlyContinue
    try {
        $python = Get-BootstrapPython
        $recorder = Join-Path $PluginDir 'libs/zdd/src/zdd/lifecycle.py'
        if (-not (Test-Path -LiteralPath $recorder -PathType Leaf)) {
            $recorder = Join-Path $PluginDir '../../libs/zdd/src/zdd/lifecycle.py'
        }
        if (-not $python -or -not (Test-Path -LiteralPath $recorder -PathType Leaf)) {
            [Console]::Error.WriteLine('[WARN] Lifecycle record unavailable: bootstrap Python or payload recorder is missing')
            return
        }
        $routingDir = if ($env:AGENT_DISPATCH_ROUTING_DIR) { $env:AGENT_DISPATCH_ROUTING_DIR } else { $InstallDir }
        $diagnostic = ''
        $arguments = @('-I', $recorder, 'record', '--config-dir', $routingDir,
            '--service', 'agent-dispatch', '--action', $script:InstallerLifecycleAction,
            '--outcome', $Outcome, '--pid', "$PID", '--version', "$SrcVersion")
        $null = Invoke-Hidden -FilePath $python -ArgList $arguments -ErrorOutput ([ref]$diagnostic)
        if ($diagnostic) { [Console]::Error.Write($diagnostic) }
        if ($LASTEXITCODE -ne 0) {
            [Console]::Error.WriteLine('[WARN] Lifecycle recorder failed; installer outcome is unchanged')
        }
    } catch {
        [Console]::Error.WriteLine("[WARN] Lifecycle recorder unavailable: $($_.Exception.Message)")
    } finally {
        $global:LASTEXITCODE = $savedExit
    }
}

$script:InstallerLifecycleAction = if ($Action -in @('install', 'provision')) { 'install' }
    elseif ($Action -in @('update', 'start', 'stop')) { $Action } else { '' }
$script:InstallerLifecycleOutcome = 'fail'
if ($script:InstallerLifecycleAction) { Write-InstallerLifecycle begin }
Assert-InstallActions
if ($Action -in @('install', 'update', 'provision', 'stamp', 'prepare')) {
    Initialize-SourceRuntime
    if ($WheelProfile) {
        Initialize-NativeWheelRuntime -Python $WheelPython -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-dispatch' -Root $InstallDir
    }
    Assert-SourceRuntime
}
if ($Action -in @('install', 'update', 'provision') -and -not $PreserveSupervisors) {
    . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
    Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
}
switch ($Action) {
    'install'   { Invoke-Install }
    'prepare'   { Install-Runtime -PrepareOnly }
    'update'    { Invoke-Update }
    'start'     { Invoke-Start }
    'stop'      { Invoke-Stop }
    'status'    { Invoke-Status }
    'uninstall' { Invoke-Uninstall }
    'stamp'     { Invoke-Stamp }
    'provision' { Invoke-Install }
}
$script:InstallerLifecycleOutcome = 'ok'
exit 0

} catch {
    $failure = $_
    $cause = $failure.Exception
    while ($cause) {
        $marker = $cause.Data['AgentDispatch.ActionPolicyRefusal']
        if ($marker -is [bool] -and $marker) {
            $installerActionRefusal = $failure
            break
        }
        $cause = $cause.InnerException
    }
    if (-not $installerActionRefusal) { throw }
    [Console]::Error.WriteLine($installerActionRefusal.ToString())
} finally {
    try {
        if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') {
            Stop-RuntimeConstruction
        }
    } catch {
        $script:InstallerLifecycleOutcome = 'fail'
        if (-not $installerActionRefusal) { throw }
        [Console]::Error.WriteLine("[agent-dispatch] Action policy refusal cleanup also failed: $($_.Exception.Message)")
    } finally {
        if ($script:InstallerLifecycleAction) {
            Write-InstallerLifecycle $script:InstallerLifecycleOutcome
        }
    }
    if ($installerActionRefusal) { exit 3 }
}
