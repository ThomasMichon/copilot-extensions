<#
.SYNOPSIS
    agent-index installer / lifecycle manager. PS5+ compatible.
.DESCRIPTION
    Canonical installer for the agent-index runtime service shell.
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'update', 'status', 'start', 'stop', 'ensure', 'uninstall', 'engine', 'engine-update', 'register-tasks', 'task-retire', 'stamp', 'provision', 'cell-provision', 'cell-recover', 'slot-provision', 'slot-validate', 'slot-complete', 'slot-completion-validate', 'slot-cutover')]
    [string]$Action = 'install',
    [string]$InstallDir,
    [string]$InstallationConfig,
    [string[]]$ScheduledTaskNames,
    [string]$Context,
    [string]$ExpectedMarketplaceId,
    [string]$DurableHome,
    [string]$OriginPayloadRoot,
    [string]$ExpectedNamespaceGeneration,
    [string]$ExpectedInstallGeneration,
    [string]$ExpectedCurrentVersion,
    [string]$TargetPayloadRoot,
    [string]$TargetPayloadVersion,
    [string]$TargetSnapshotId,
    [string]$TargetRuntimeVersion,
    [switch]$ExpectCurrentAbsent,
    [switch]$NoService,
    [switch]$Purge,
    [switch]$Force,
    # Allow the task-scheduling STEP to self-elevate (UAC) when this machine
    # refuses scheduled-task CREATION without admin. Opt-in only; default is
    # user-mode with no elevation. Never elevates install/update -- only the
    # `register-tasks` action (see docs/install-contract.md § Hard rules).
    [switch]$AllowTaskElevation,

    # DEPRECATED / no-op (Thread B): the graceful zdd cutover
    # (Invoke-ServiceCutover -> `agent_index deploy`) is already the DEFAULT on
    # `update` whenever a live, healthy service is running -- activation always
    # cuts over automatically, so this opt-in is not required. The switch is
    # still ACCEPTED (so a caller such as the launch-path reconciler, which
    # appends it whenever a plugin declares `"zeroDowntimeUpdate": true`,
    # doesn't break) but has no effect.
    [switch]$ZeroDowntime,

    # Preview mode for the 'uninstall' action: print what WOULD be removed
    # without touching the filesystem, scheduled tasks, or services.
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
        $Action -notin @('install', 'update', 'provision') -or $Context) {
        throw 'Closed wheels require profile, directory, Python and UV for install, update or provision'
    }
}
$NativeWheelSelection = $null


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
. (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine\installer-engine.ps1')

function Get-BootstrapPython {
    param([switch]$ExternalOnly)
    if ($WheelProfile -and $Action -ne 'uninstall') { return $WheelPython }
    $uvOptions = @{}
    $bootstrapRoot = if ($InstallDir) { $InstallDir } else { Join-Path $env:USERPROFILE '.agent-index' }
    $privateUv = Join-Path $bootstrapRoot 'tool\uv.exe'
    if (-not (Get-Command uv -CommandType Application -ErrorAction SilentlyContinue) -and
        [IO.File]::Exists($privateUv)) { $uvOptions.UvPath = $privateUv }
    return Resolve-NativeBootstrapPython -Action $Action -Root $InstallDir `
        -BootstrapDirectory (Split-Path -Parent $script:InstallerDependencyPolicy) @uvOptions
}

function Get-FiniteUninstallPython {
    param([Parameter(Mandatory)][string]$InstallRoot)
    $probe = @'
import sys
assert sys.version_info >= (3, 11)
from pathlib import Path
root = Path(sys.argv[1]).absolute()
assert ".." not in root.parts
roots = (root, root.resolve())
paths = (sys.argv[2], sys.executable, sys.prefix, sys.base_prefix,
         getattr(sys, "_base_executable", sys.executable))
for value in paths:
    path = Path(value).absolute()
    for actual in (path, path.resolve(strict=True)):
        assert all(not actual.is_relative_to(boundary) for boundary in roots)
print(Path(sys.executable).resolve(strict=True))
'@
    try {
        $InstallDir = $InstallRoot
        $candidate = Get-BootstrapPython -ExternalOnly
        if (-not $candidate) { return $null }
        $nativeError = ''
        $selected = Invoke-Hidden -FilePath $candidate -ArgList @(
            '-I', '-B', '-X', 'utf8', '-c', $probe, $InstallRoot, $candidate
        ) -ErrorOutput ([ref]$nativeError) -CaptureEncoding ([Text.UTF8Encoding]::new($false))
        if ($LASTEXITCODE -eq 0 -and $selected -and [IO.File]::Exists($selected.Trim())) {
            return $selected.Trim()
        }
    } catch { }
    return $null
}

function Invoke-IndexFiniteUninstall {
    param([string]$Root, [string]$Mode)
    # This admission also runs before the installer's normal native-helper import.
    . (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')
    $python = Get-FiniteUninstallPython -InstallRoot $Root
    if (-not $python) { throw 'Index uninstall requires prepared uv-managed Python outside runtime and prefix closure' }
    $helper = Join-Path (Split-Path -Parent $script:InstallerDependencyPolicy) 'installer_engine_uninstall.py'
    $nativeError = ''
    $output = Invoke-Hidden -FilePath $python -ArgList @(
        '-I', '-B', $helper, '--payload-root', (Split-Path $PSScriptRoot),
        '--plugin-id', 'agent-index', '--root', $Root,
        '--shell', (Get-Process -Id $PID).Path, $Mode
    ) -ErrorOutput ([ref]$nativeError)
    if ($LASTEXITCODE -ne 0) { throw "Index finite runtime uninstall refused: $nativeError" }
    if ($output) { Write-Host $output.Trim() }
}

. (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')
# Capture caller-relative selectors before driver entry or self-staging changes CWD.
$originalFileSystemCwd = $ExecutionContext.SessionState.Path.CurrentFileSystemLocation.ProviderPath
if ($InstallDir) {
    if ($Action -eq 'uninstall' -and ($InstallDir -split '[/\\]') -contains '..') {
        throw 'Index uninstall refuses parent-traversal components'
    }
    if (-not [IO.Path]::IsPathRooted($InstallDir)) { $InstallDir = Join-Path $originalFileSystemCwd $InstallDir }
    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    $PSBoundParameters['InstallDir'] = $InstallDir
}
foreach ($selector in @('AGENT_INDEX_CONFIG', 'AGENT_INDEX_CONFIG_ROOT', 'AGENT_INDEX_REPO', 'AGENT_INDEX_ENGINE_HOME')) {
    $value = [Environment]::GetEnvironmentVariable($selector, 'Process')
    if ($value) {
        $value = $value -replace '^~(?=[\\/]|$)', $env:USERPROFILE
        if (-not [IO.Path]::IsPathRooted($value)) { $value = Join-Path $originalFileSystemCwd $value }
        [Environment]::SetEnvironmentVariable($selector, [IO.Path]::GetFullPath($value), 'Process')
    }
}
$policySelector = if ($InstallationConfig) { $InstallationConfig } else { $env:AGENT_INDEX_INSTALLATION_CONFIG }
if ($policySelector) {
    if (-not [IO.Path]::IsPathRooted($policySelector)) { $policySelector = Join-Path $originalFileSystemCwd $policySelector }
    $env:AGENT_INDEX_INSTALLATION_CONFIG = [IO.Path]::GetFullPath($policySelector)
    if ($InstallationConfig) { $PSBoundParameters['InstallationConfig'] = $env:AGENT_INDEX_INSTALLATION_CONFIG }
}
if ($ScheduledTaskNames -and $Action -ne 'task-retire') { throw '-ScheduledTaskNames is only supported by task-retire' }
if ($env:OS -eq 'Windows_NT' -and
    $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1' -and
    $Action -in @('install', 'update', 'provision', 'uninstall') -and
    -not ($Action -eq 'uninstall' -and $DryRun)) {
    $driverSource = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'installer_driver.py'))
    $driverContext = [regex]::Match($driverSource, '(?ms)^CONTEXT_KEYS = \((.*?)^\)').Groups[1].Value
    foreach ($selector in @('AGENT_INDEX_INSTALLATION_CONFIG', 'AGENT_INDEX_CONFIG_ROOT')) {
        if ([Environment]::GetEnvironmentVariable($selector, 'Process') -and
            $driverContext -notmatch ('"' + $selector + '"')) {
            throw "Native Index driver cannot retain $selector; use the installation-root default or update the driver"
        }
    }
    $driverPayload = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $driverRoot = if ($InstallDir) { [IO.Path]::GetFullPath($InstallDir) }
        else { Join-Path $env:USERPROFILE '.agent-index' }
    $driverOptions = @()
    foreach ($name in @('NoService', 'Purge', 'Force', 'ZeroDowntime', 'AllowTaskElevation', 'DryRun')) {
        if ($PSBoundParameters.ContainsKey($name) -and [bool]$PSBoundParameters[$name]) {
            $driverOptions += $name
        }
    }
    $bootstrapOptions = @{}
    if (-not $WheelProfile -and $Action -ne 'uninstall') {
        $bootstrapOptions.BootstrapPython = Get-BootstrapPython
        if (-not $bootstrapOptions.BootstrapPython) {
            throw 'Native Index installation requires prepared uv-managed Python; run explicit setup first'
        }
    }
    $driverEntry = Enter-NativeInstallerDriver -Payload $driverPayload -Root $driverRoot `
        -Plugin 'agent-index' -Action $Action -Options $driverOptions `
        -WheelProfile $WheelProfile -WheelDirectory $WheelDirectory -WheelPython $WheelPython -WheelUv $WheelUv `
        @bootstrapOptions
    if (-not $driverEntry.Participant -or $driverEntry.ExitCode -ne 0) { exit $driverEntry.ExitCode }
    $driverPython = $driverEntry.Python
    $driverArguments = $driverEntry.Arguments
}

# Preserve the invoking repository across the install-contract self-stage,
# whose child intentionally runs from HOME with absolute staged inputs.
if (-not $env:AGENT_INDEX_REPO) {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $candidate = @(& git rev-parse --show-toplevel 2>$null)
        if ($LASTEXITCODE -eq 0 -and $candidate.Count -gt 0) {
            $resolved = ("$($candidate[-1])").Trim()
            if ($resolved) { $env:AGENT_INDEX_REPO = $resolved }
        }
    } finally {
        $ErrorActionPreference = $previousPreference
    }
}

$probePayload = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
    [IO.Path]::GetFullPath($env:COPILOT_PLUGIN_STAGED_FROM)
} else {
    (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
}

# Refuse every mutating lifecycle action before self-staging touches the legacy
# runtime. Status remains read-only and does not need mutation authorization.
if ($Action -notin @(
    'status',
    'cell-provision',
    'cell-recover',
    'slot-provision',
    'slot-validate',
    'slot-complete',
    'slot-completion-validate',
    'slot-cutover'
)) {
    $probeLegacyRoot = if ($InstallDir) {
        [IO.Path]::GetFullPath($InstallDir)
    } else {
        Join-Path $env:USERPROFILE '.agent-index'
    }
    $legacyProbe = Join-Path $PSScriptRoot 'installation-context\legacy-entrypoint-probe.ps1'
    if (-not (Test-Path -LiteralPath $legacyProbe -PathType Leaf)) {
        Write-Host '  [FAIL] Legacy mutation probe is unavailable' -ForegroundColor Red
        exit 1
    }
    $probeHost = (Get-Process -Id $PID).Path
    $authorizationPayload = if (Test-Path -LiteralPath (Join-Path $probePayload 'payload-invocation.json') -PathType Leaf) {
        $probePayload
    } else {
        (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
    }
    & $probeHost -NoProfile -ExecutionPolicy Bypass -File $legacyProbe `
        -PayloadRoot $authorizationPayload -LegacyRoot $probeLegacyRoot
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if ($Action -eq 'uninstall') {
        Invoke-IndexFiniteUninstall -Root $probeLegacyRoot -Mode '--check'
    }
}

# Status and dependency-light cell-slot actions do not enter the self-stage
# block that creates and reaps legacy staging directories.
$cellSlotAction = $Action -in @(
    'cell-provision',
    'cell-recover',
    'slot-provision',
    'slot-validate',
    'slot-complete',
    'slot-completion-validate',
    'slot-cutover'
)
if ($cellSlotAction) {
    Set-Location -LiteralPath $env:USERPROFILE
    [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
}
$skipSelfStage = $Action -in @(
    'status',
    'task-retire',
    'register-tasks',
    'cell-provision',
    'cell-recover',
    'slot-provision',
    'slot-validate',
    'slot-complete',
    'slot-completion-validate',
    'slot-cutover'
)

# agent-index provisions a host server venv (lancedb/pyarrow/numpy/fastapi), so
# the shared 480s watchdog default can expire during cold wheel builds. Keep any
# explicit operator override authoritative; supply 900s only as default.
$script:InstallerWatchdogDefaultApplied = $false
if (-not $env:AGENT_INDEX_INSTALL_DEADLINE_SEC -and -not $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC) { $env:AGENT_INDEX_INSTALL_DEADLINE_SEC = '900'; $script:InstallerWatchdogDefaultApplied = $true }

if (-not $skipSelfStage) {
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
}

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


if ($env:AGENT_INDEX_ALLOW_DOWNGRADE -eq '1') { $Force = $true }

function Write-Ok      { param([string]$Msg) Write-Host "  [OK]   $Msg" -ForegroundColor Green }
function Write-Skip    { param([string]$Msg) Write-Host "  [SKIP] $Msg" -ForegroundColor Cyan }
function Write-Fail    { param([string]$Msg) Write-Host "  [FAIL] $Msg" -ForegroundColor Red }
function Write-Warn    { param([string]$Msg) Write-Host "  [WARN] $Msg" -ForegroundColor Yellow }
function Write-Step    { param([string]$Msg) Write-Host "  ...    $Msg" -ForegroundColor DarkGray }

$PluginDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PkgSrcDir = Join-Path $PluginDir 'src\agent_index'
if (-not $InstallDir) { $InstallDir = Join-Path $env:USERPROFILE '.agent-index' }
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
$VenvDir  = Join-Path $InstallDir '.venv'
# The historical (pre-versioned-runtime) real venv/junction path -- distinct
# from $VenvDir/$LinkDir below, which the versioned-runtime block repoints at
# the freshly-built versions/<v> slot (always a real, non-link directory).
# Guarding a legacy-migration stop MUST use this real path, never the
# build-target one, or the guard fires on every routine update and force-stops
# the daemon each time (service-lifecycle-supervision.md's "Guard a
# legacy-migration stop on the real link path, not the built slot" gotcha).
$LegacyVenvDir = $VenvDir
$LocalBin = Join-Path $env:USERPROFILE '.local\bin'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
$TaskName = 'agent-index'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$EnvFile = Join-Path $InstallDir 'service.env'
$Launcher = Join-Path $InstallDir 'service.ps1'

# === engine-daemon: durable, persistent embedding-engine runtime =============
# The heavy embedding stack (torch + transformers + sentence-transformers) lives
# in a DURABLE venv OUTSIDE the versioned service runtime, at
# AGENT_INDEX_ENGINE_HOME (default ~/.agent-index/engine). It is provisioned ONCE
# and preserved across service updates -- a routine `update` swaps only the
# versioned service runtime + junction and never rebuilds torch or restarts the
# warm engine daemon (effort agent-index-engine-daemon; vision §warm-durable-engine).
$EngineHome = if ($env:AGENT_INDEX_ENGINE_HOME) { $env:AGENT_INDEX_ENGINE_HOME } else { '~/.agent-index/engine' }
$EngineHome = $EngineHome -replace '^~', $env:USERPROFILE
$EngineHome = [System.IO.Path]::GetFullPath(($EngineHome -replace '/', '\'))
$EngineVenv       = Join-Path $EngineHome '.venv'
$EngineVenvPython = Join-Path $EngineVenv 'Scripts\python.exe'
$EngineTaskName   = 'agent-index-engine'
$EngineEnvFile    = Join-Path $EngineHome 'engine.env'
$EngineLauncher   = Join-Path $EngineHome 'engine.ps1'
# === end engine-daemon ======================================================
. (Join-Path $PSScriptRoot 'scheduling-policy.ps1')

# === install-contract:v3 versioned-venv (agent-index: .venv-as-junction) ===
# Build each version into versions/<version> and make the historical `.venv`
# path a junction into the active slot. ALWAYS versioned -- the env opt-out
# (AGENT_INDEX_VERSIONED / COPILOT_EXT_NO_VERSIONED) is retired; the code below reads neither var.
$LinkDir          = $VenvDir
$LinkPython       = $VenvPython
$VersionedRuntime = $false
$SrcVersion       = $null
if ($true) {  # always versioned (junction-free marker model; COPILOT_EXT_NO_VERSIONED retired)
    $pyprojForVer = Join-Path $PluginDir 'pyproject.toml'
    if (Test-Path $pyprojForVer) {
        $vl = Select-String -Path $pyprojForVer -Pattern '^\s*version\s*=' | Select-Object -First 1
        if ($vl) { $SrcVersion = ($vl.Line -replace '.*=\s*"([^"]+)".*', '$1') }
    }
    if ($SrcVersion) {
        $VersionedRuntime = $true
        $VenvDir = Join-Path (Join-Path $InstallDir 'versions') $SrcVersion
        $VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
        $LinkDir = $VenvDir
        $LinkPython = $VenvPython
    }
}

if ($Action -in @('cell-provision', 'cell-recover', 'slot-cutover')) {
    if ([string]::IsNullOrWhiteSpace($Context)) {
        Write-Fail "$Action requires -Context; ambient COPILOT_EXTENSIONS_CONTEXT is not authorization"
        exit 2
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedMarketplaceId)) {
        Write-Fail "$Action requires -ExpectedMarketplaceId"
        exit 2
    }
    $cellRuntime = Join-Path $PSScriptRoot 'cell-runtime.py'
    if (-not (Test-Path -LiteralPath $cellRuntime -PathType Leaf)) {
        Write-Fail 'Installation-cell runtime coordinator is unavailable'
        exit 1
    }
    $cellPython = Get-BootstrapPython
    if (-not $cellPython) {
        Write-Fail 'Installation-cell lifecycle requires prepared uv-managed Python; run explicit setup first'
        exit 1
    }
    $cellArgs = @(
        $cellRuntime,
        $Action,
        '--context', $Context,
        '--expected-marketplace-id', $ExpectedMarketplaceId
    )
    if ($DurableHome) {
        $cellArgs += @('--durable-home', $DurableHome)
    }
    if ($Action -eq 'cell-provision') {
        if ($OriginPayloadRoot) {
            $cellArgs += @('--origin-payload-root', $OriginPayloadRoot)
        }
    } elseif ($Action -eq 'slot-cutover') {
        if (
            [string]::IsNullOrWhiteSpace($ExpectedNamespaceGeneration) -or
            [string]::IsNullOrWhiteSpace($ExpectedInstallGeneration)
        ) {
            Write-Fail 'slot-cutover requires expected namespace and install generations'
            exit 2
        }
        if (
            [string]::IsNullOrWhiteSpace($TargetPayloadRoot) -or
            [string]::IsNullOrWhiteSpace($TargetPayloadVersion) -or
            [string]::IsNullOrWhiteSpace($TargetSnapshotId) -or
            [string]::IsNullOrWhiteSpace($TargetRuntimeVersion)
        ) {
            Write-Fail 'slot-cutover requires explicit target payload, snapshot, and runtime identity'
            exit 2
        }
        if (
            ($ExpectCurrentAbsent -and $ExpectedCurrentVersion) -or
            (-not $ExpectCurrentAbsent -and
                [string]::IsNullOrWhiteSpace($ExpectedCurrentVersion))
        ) {
            Write-Fail 'slot-cutover requires exactly one current-version expectation'
            exit 2
        }
        $cellArgs += @(
            '--expected-namespace-generation', $ExpectedNamespaceGeneration,
            '--expected-install-generation', $ExpectedInstallGeneration,
            '--target-payload-root', $TargetPayloadRoot,
            '--target-payload-version', $TargetPayloadVersion,
            '--target-snapshot-id', $TargetSnapshotId,
            '--target-runtime-version', $TargetRuntimeVersion
        )
        if ($ExpectCurrentAbsent) {
            $cellArgs += '--expect-current-absent'
        } else {
            $cellArgs += @('--expected-current-version', $ExpectedCurrentVersion)
        }
    }
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
    Set-Location -LiteralPath $env:USERPROFILE
    [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
    & $cellPython -I -B -X utf8 @cellArgs
    exit $LASTEXITCODE
}

if ($Action -in @(
    'slot-provision',
    'slot-validate',
    'slot-complete',
    'slot-completion-validate'
)) {
    if ([string]::IsNullOrWhiteSpace($Context)) {
        Write-Fail "$Action requires -Context; ambient COPILOT_EXTENSIONS_CONTEXT is not authorization"
        exit 2
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedMarketplaceId)) {
        Write-Fail "$Action requires -ExpectedMarketplaceId"
        exit 2
    }
    if (-not $SrcVersion) {
        Write-Fail 'Cannot determine plugin version from pyproject.toml'
        exit 1
    }
    $slotRunner = Join-Path $PSScriptRoot 'installation-context\installation-context.ps1'
    if (-not (Test-Path -LiteralPath $slotRunner -PathType Leaf)) {
        Write-Fail 'Installation-context runner is unavailable'
        exit 1
    }
    $slotArgs = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $slotRunner,
        $Action,
        '-Context', $Context,
        '-ExpectedMarketplaceId', $ExpectedMarketplaceId,
        '-ExpectedPluginId', 'agent-index',
        '-ExpectedPayloadRoot', $PluginDir,
        '-ExpectedPayloadVersion', $SrcVersion,
        '-SnapshotId', $SrcVersion,
        '-RuntimeVersion', $SrcVersion
    )
    if ($DurableHome) { $slotArgs += @('-DurableHome', $DurableHome) }
    & (Get-Process -Id $PID).Path @slotArgs
    exit $LASTEXITCODE
}

function Test-VenvIsLink {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $false }
    try { return [bool]((Get-Item $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) }
    catch { return $false }
}

function Test-RuntimeOrigin {
    param([string]$Python, [string]$Slot)
    if (
        -not (Test-Path -LiteralPath $Python -PathType Leaf) -or
        -not (Test-Path -LiteralPath $Slot -PathType Container)
    ) {
        return $false
    }
    $priorCwd = [IO.Directory]::GetCurrentDirectory()
    $priorLocation = Get-Location
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        Set-Location -LiteralPath $Slot
        [IO.Directory]::SetCurrentDirectory($Slot)
        $originOutput = @(
            & $Python -I -B -X utf8 -c (
                'from pathlib import Path; import agent_index; ' +
                'print(Path(agent_index.__file__).resolve())'
            ) 2>$null
        )
        if ($LASTEXITCODE -ne 0 -or $originOutput.Count -eq 0) {
            return $false
        }
        $origin = [IO.Path]::GetFullPath(("$($originOutput[-1])").Trim())
        $slotRoot = (Resolve-Path -LiteralPath $Slot).Path.TrimEnd(
            [IO.Path]::DirectorySeparatorChar,
            [IO.Path]::AltDirectorySeparatorChar
        )
        return (
            (Test-Path -LiteralPath $origin -PathType Leaf) -and
            $origin.StartsWith(
                $slotRoot + [IO.Path]::DirectorySeparatorChar,
                [StringComparison]::OrdinalIgnoreCase
            )
        )
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $previousPreference
        Set-Location -LiteralPath $priorLocation
        [IO.Directory]::SetCurrentDirectory($priorCwd)
    }
}

function Invoke-VersionedActivate {
    if (-not $VersionedRuntime) { return $true }
    $publicationMutex = Enter-IndexStampLock -Scope 'Publish'
    try {
    Assert-SourceRuntime
    if (-not (Test-IndexPublicationFresh -Version $SrcVersion -AllowDowngrade $Force)) {
        Write-Skip 'Keeping newer runtime or stamp -- not activating an older slot'
        return $true
    }
    if ((Test-Path $LegacyVenvDir) -and -not (Test-VenvIsLink $LegacyVenvDir)) {
        try { Invoke-Stop | Out-Null } catch {}
    }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = $VenvPython
    if (-not (Test-Path -LiteralPath $py -PathType Leaf)) {
        Write-Fail "Refusing to activate runtime slot without its target interpreter: $py"
        return $false
    }
    & $py -B $vr --root $InstallDir --link-name '.venv' is-complete $SrcVersion *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Refusing to activate incomplete runtime slot versions/$SrcVersion"
        return $false
    }
    if (-not (Test-RuntimeOrigin -Python $py -Slot $VenvDir)) {
        Write-Fail "Refusing to activate runtime slot versions/$SrcVersion because agent_index is not importable"
        return $false
    }
    & $py -B $vr --root $InstallDir --link-name '.venv' activate $SrcVersion --no-link 2>&1 |
        ForEach-Object { Write-Host "  ...    $_" -ForegroundColor DarkGray }
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Failed to activate versioned venv (.venv -> versions/$SrcVersion)"
        return $false
    }
    Write-Ok "Runtime version $SrcVersion active (.venv -> versions/$SrcVersion)"
    return $true
    } finally {
        [void]$publicationMutex.ReleaseMutex(); $publicationMutex.Dispose()
    }
}

function Get-VersionedCurrent {
    if (-not $VersionedRuntime) { return '' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path $LinkPython) { $LinkPython } elseif (Test-Path $VenvPython) { $VenvPython } else { $null }
    if (-not $py) { return '' }
    $out = & $py -B $vr --root $InstallDir --link-name '.venv' current 2>$null
    return ("$out").Trim()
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
    & $py @gcArgs 2>&1 | ForEach-Object { Write-Host "  ...    gc: $_" -ForegroundColor DarkGray }
    $ErrorActionPreference = $prevEAP
}
# === end install-contract:v3 versioned-venv ===

# === install-contract:v3 source-kind -- keep byte-identical across plugins ===
# Vendored under the Copilot CLI installed-plugins dir => marketplace;
# anything else (a git checkout) => local.
# === install-contract:v4 marker/toss helpers (#935) ===
function Get-PayloadHash(
    [long]$MaxEntries = 100000,
    [long]$MaxPathBytes = 4096,
    [long]$MaxContentBytes = 4294967296
) {
    if ($NativeWheelSelection) {
        return (Get-NativeWheelSelection -Python $WheelPython `
            -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-index' `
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
    <# Match installation-context snapshot content hashing over the whole payload.
       All non-root entries, including root snapshot-provenance.json, count
       toward the limits; only its digest record is excluded. #>
    $strictUtf8 = New-Object System.Text.UTF8Encoding($false, $true)
    $root = Get-Item -LiteralPath $PluginDir -Force -ErrorAction Stop
    if (-not $root.PSIsContainer -or
        (($root.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "Payload root must be an ordinary directory: $PluginDir"
    }
    $payloadIsWindows = $env:OS -eq 'Windows_NT'
    $statCommand = $null
    if (-not $payloadIsWindows) {
        $statCommand = Get-Command stat -CommandType Application -ErrorAction Stop |
            Select-Object -First 1
    }
    if ($payloadIsWindows -and -not ('CePayloadDirectoryState' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

public static class CePayloadDirectoryState {
    private const uint SHARE_READ = 1, SHARE_WRITE = 2, SHARE_DELETE = 4;
    private const uint OPEN_EXISTING = 3;
    private const uint OPEN_REPARSE = 0x00200000;
    private const uint BACKUP_SEMANTICS = 0x02000000;
    private const uint DIRECTORY = 0x10, REPARSE = 0x400;
    [StructLayout(LayoutKind.Sequential)]
    private struct Info {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Creation;
        public System.Runtime.InteropServices.ComTypes.FILETIME Access;
        public System.Runtime.InteropServices.ComTypes.FILETIME Write;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern SafeFileHandle CreateFile(
        string path, uint access, uint share, IntPtr security, uint creation,
        uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandle(
        SafeFileHandle handle, out Info info);
    public static string Inspect(string path) {
        using (SafeFileHandle handle = CreateFile(
            path, 0, SHARE_READ | SHARE_WRITE | SHARE_DELETE, IntPtr.Zero,
            OPEN_EXISTING, OPEN_REPARSE | BACKUP_SEMANTICS, IntPtr.Zero)) {
            if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
            Info info;
            if (!GetFileInformationByHandle(handle, out info)) {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
            if ((info.Attributes & REPARSE) != 0 || (info.Attributes & DIRECTORY) == 0) {
                throw new IOException("path is not an ordinary directory");
            }
            return string.Format(
                "{0:x8}:{1:x8}{2:x8}|{3:x8}{4:x8}|{5:x8}{6:x8}|{7:x8}",
                info.Volume, info.IndexHigh, info.IndexLow,
                info.Write.dwHighDateTime, info.Write.dwLowDateTime,
                info.Creation.dwHighDateTime, info.Creation.dwLowDateTime,
                info.Attributes);
        }
    }
}
'@
    }
    function Get-PayloadKind($Entry, [string]$Relative) {
        if (($Entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Payload content may not contain symbolic links or reparse points: $Relative"
        }
        if ($payloadIsWindows) {
            return $(if ($Entry.PSIsContainer) { 'directory' } else { 'file' })
        }
        if ([Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
                [Runtime.InteropServices.OSPlatform]::Linux
            )) {
            $kind = ("" + (& $statCommand.Source '--format=%F' '--' $Entry.FullName)).Trim()
            if ($LASTEXITCODE -ne 0) { throw "Cannot inspect payload content: $Relative" }
            if ($kind -ceq 'directory') { return 'directory' }
            if ($kind -ceq 'regular file' -or $kind -ceq 'regular empty file') {
                return 'file'
            }
        } elseif ([Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
                [Runtime.InteropServices.OSPlatform]::OSX
            )) {
            $kind = ("" + (& $statCommand.Source '-f' '%HT' $Entry.FullName)).Trim()
            if ($LASTEXITCODE -ne 0) { throw "Cannot inspect payload content: $Relative" }
            if ($kind -ceq 'Directory') { return 'directory' }
            if ($kind -ceq 'Regular File') { return 'file' }
        } else {
            throw 'Payload content classification is unavailable on this platform'
        }
        throw "Payload content entries must be ordinary files or directories: $Relative"
    }
    function Get-PayloadDirectoryToken([string]$Path, [string]$Relative) {
        $entry = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ((Get-PayloadKind $entry $Relative) -cne 'directory') {
            throw "Payload content changed during hashing: $Relative"
        }
        if ($payloadIsWindows) {
            return [CePayloadDirectoryState]::Inspect($Path)
        }
        if ([Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
                [Runtime.InteropServices.OSPlatform]::Linux
            )) {
            $token = & $statCommand.Source '--format=%d|%i|%s|%y|%z' '--' $Path
        } else {
            $token = & $statCommand.Source '-f' '%d|%i|%z|%m|%c' $Path
        }
        if ($LASTEXITCODE -ne 0) { throw "Cannot inspect payload directory: $Relative" }
        return "" + $token
    }
    function Get-PayloadFileToken($Entry) {
        return (
            [string]$Entry.Length + '|' +
            [string]$Entry.LastWriteTimeUtc.Ticks + '|' +
            [string]$Entry.CreationTimeUtc.Ticks + '|' +
            [string][int64]$Entry.Attributes
        )
    }
    function Get-PayloadTreeState {
        $files = [Collections.Generic.SortedDictionary[string, object]]::new(
            [StringComparer]::Ordinal
        )
        $entries = [Collections.Generic.SortedDictionary[string, string]]::new(
            [StringComparer]::Ordinal
        )
        $directoryStates = [Collections.Generic.SortedDictionary[string, string]]::new(
            [StringComparer]::Ordinal
        )
        $directories = [Collections.Stack]::new()
        $directories.Push([pscustomobject]@{ path = $PluginDir; relative = '' })
        [long]$entryCount = 0
        [long]$totalBytes = 0
        while ($directories.Count -gt 0) {
            $directory = $directories.Pop()
            $directoryKey = if ($directory.relative) {
                ([BitConverter]::ToString(
                    $strictUtf8.GetBytes($directory.relative)
                )).Replace('-', '')
            } else { '' }
            $directoryStates.Add(
                $directoryKey,
                (Get-PayloadDirectoryToken $directory.path $directory.relative)
            )
            $enumerator = [IO.Directory]::EnumerateFileSystemEntries(
                $directory.path
            ).GetEnumerator()
            try {
                while ($enumerator.MoveNext()) {
                    $entryPath = [string]$enumerator.Current
                    $entryName = [IO.Path]::GetFileName($entryPath)
                    $relative = if ($directory.relative) {
                        $directory.relative + '/' + $entryName
                    } else { $entryName }
                    $pathBytes = $strictUtf8.GetBytes($relative)
                    if ($pathBytes.Length -gt $MaxPathBytes) {
                        throw "Payload content relative path exceeds the $MaxPathBytes-byte UTF-8 limit: $relative"
                    }
                    $entryCount++
                    if ($entryCount -gt $MaxEntries) {
                        throw "Payload content exceeds the $MaxEntries-entry limit"
                    }
                    $entry = Get-Item -LiteralPath $entryPath `
                        -Force -ErrorAction Stop
                    $kind = Get-PayloadKind $entry $relative
                    $sortKey = ([BitConverter]::ToString($pathBytes)).Replace('-', '')
                    $entries.Add($sortKey, $kind)
                    if ($kind -ceq 'directory') {
                        $directories.Push([pscustomobject]@{
                            path = $entry.FullName
                            relative = $relative
                        })
                        continue
                    }
                    [long]$length = $entry.Length
                    if ($length -gt ($MaxContentBytes - $totalBytes)) {
                        throw "Payload content exceeds the $MaxContentBytes-byte regular-file limit"
                    }
                    $totalBytes += $length
                    if ($directory.relative -or
                        $entry.Name -cne 'snapshot-provenance.json') {
                        $files.Add($sortKey, [pscustomobject]@{
                            path = $entry.FullName
                            relativeBytes = $pathBytes
                            token = Get-PayloadFileToken $entry
                        })
                    }
                }
            }
            finally {
                if ($enumerator -is [IDisposable]) {
                    $enumerator.Dispose()
                }
            }
        }
        return [pscustomobject]@{
            files = $files
            entries = $entries
            directories = $directoryStates
            entryCount = $entryCount
            totalBytes = $totalBytes
        }
    }
    function Assert-PayloadTreeState($Before, $After) {
        if ($Before.entryCount -ne $After.entryCount -or
            $Before.totalBytes -ne $After.totalBytes -or
            $Before.entries.Count -ne $After.entries.Count -or
            $Before.directories.Count -ne $After.directories.Count) {
            throw 'Payload content tree changed during hashing'
        }
        foreach ($pair in $Before.entries.GetEnumerator()) {
            if (-not $After.entries.ContainsKey($pair.Key) -or
                $After.entries[$pair.Key] -cne $pair.Value) {
                throw 'Payload content tree changed during hashing'
            }
        }
        foreach ($pair in $Before.directories.GetEnumerator()) {
            if (-not $After.directories.ContainsKey($pair.Key) -or
                $After.directories[$pair.Key] -cne $pair.Value) {
                throw 'Payload content tree changed during hashing'
            }
        }
    }
    $before = Get-PayloadTreeState
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        foreach ($file in $before.files.Values) {
            $entry = Get-Item -LiteralPath $file.path -Force -ErrorAction Stop
            if ($entry.PSIsContainer -or
                (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or
                (Get-PayloadFileToken $entry) -cne $file.token) {
                throw "Payload content changed during hashing: $($entry.FullName)"
            }
            $stream = [IO.File]::Open(
                $file.path,
                [IO.FileMode]::Open,
                [IO.FileAccess]::Read,
                ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
            )
            $fileSha = [Security.Cryptography.SHA256]::Create()
            try {
                $fileDigest = ([BitConverter]::ToString(
                    $fileSha.ComputeHash($stream)
                )).Replace('-', '').ToLowerInvariant()
            }
            finally {
                $fileSha.Dispose()
                $stream.Dispose()
            }
            $entry = Get-Item -LiteralPath $file.path -Force -ErrorAction Stop
            if ($entry.PSIsContainer -or
                (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or
                (Get-PayloadFileToken $entry) -cne $file.token) {
                throw "Payload content changed during hashing: $($entry.FullName)"
            }
            $prefix = [byte[]]@(0x46, 0x00)
            $separator = [byte[]]@(0x00)
            $digestBytes = [Text.Encoding]::ASCII.GetBytes($fileDigest)
            $newline = [byte[]]@(0x0A)
            [void]$sha.TransformBlock($prefix, 0, $prefix.Length, $null, 0)
            [void]$sha.TransformBlock(
                $file.relativeBytes,
                0,
                $file.relativeBytes.Length,
                $null,
                0
            )
            [void]$sha.TransformBlock($separator, 0, 1, $null, 0)
            [void]$sha.TransformBlock(
                $digestBytes,
                0,
                $digestBytes.Length,
                $null,
                0
            )
            [void]$sha.TransformBlock($newline, 0, 1, $null, 0)
        }
        Assert-PayloadTreeState $before (Get-PayloadTreeState)
        [void]$sha.TransformFinalBlock([byte[]]@(), 0, 0)
        return ([BitConverter]::ToString($sha.Hash)).Replace('-', '').ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
    }
}

function Invoke-VersionedSlotClean {
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython -ExternalOnly
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I -B $vr --root $InstallDir construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $wheelOptions = Get-NativeWheelConstructionOptions -Profile $WheelProfile `
        -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-index' `
        -Uv $WheelUv -HealthModule 'agent_index' -Repair:$Force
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
    if ($script:RuntimeConstructionReuse -and
        -not (Test-Path -LiteralPath (Join-Path $VenvDir '.runtime-bootstrap') -PathType Container)) {
        throw 'Completed primary runtime lacks retained helpers; select a distinct fresh runtime generation'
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

# Resolve a vendored library path (libs\<LibName>) across multiple layouts.
# Returns the path string, or $null if not found.
function Resolve-VendoredLib {
    param([Parameter(Mandatory)][string]$LibName)
    # 1. Vendored inside agent-index (marketplace install layout)
    $candidate = Join-Path $PluginDir "libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }
    if (Get-Variable -Name SourceRuntimeIdentity -Scope Script -ValueOnly -ErrorAction SilentlyContinue) {
        throw "Source-qualified payload is missing a required vendored dependency: $LibName"
    }

    # 2. Relative path (git checkout layout)
    $candidate = Join-Path $PluginDir "..\..\libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }

    # 3. Git repo registry (~/.git-repos) -- use Python for safe YAML parsing
    $gitRepos = Join-Path $env:USERPROFILE '.git-repos'
    if (Test-Path $gitRepos) {
        try {
            $python = Get-BootstrapPython
            if ($python) {
                $probe = @'
import pathlib, os, sys
sys.path.insert(0, sys.argv[1])
from resolve_effective_config import _load_yaml_mapping
state, reg = _load_yaml_mapping(pathlib.Path(sys.argv[2]))
if state != "ready":
    raise SystemExit(1)
repo = (reg or {}).get('repos', {}).get('copilot-extensions', {})
if repo:
    p = repo.get('path', os.path.join(reg.get('srcroot', ''), 'copilot-extensions'))
    p = os.path.expanduser(p)
    lib = os.path.join(p, 'libs', sys.argv[3])
    if os.path.isfile(os.path.join(lib, 'pyproject.toml')):
        print(lib)
        raise SystemExit(0)
raise SystemExit(1)
'@
                $nativeError = ''
                $result = Invoke-Hidden -FilePath $python -ArgList @(
                    '-I', '-S', '-B', '-X', 'utf8', '-c', $probe, $PSScriptRoot, $gitRepos, $LibName
                ) -ErrorOutput ([ref]$nativeError) -TimeoutMilliseconds 30000 -CleanupMilliseconds 3000 `
                    -CaptureEncoding ([Text.UTF8Encoding]::new($false))
                if ($LASTEXITCODE -eq 0 -and $result) {
                    return $result.Trim()
                }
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

# zero-downtime cutover primitives (module ``zdd``), extracted from agent-bridge.
function Resolve-Zdd { return (Resolve-VendoredLib -LibName 'zdd') }

# Check if the zdd cutover lib is already importable in the venv.
function Test-ZddInstalled {
    if (-not (Test-Path $VenvPython)) { return $false }
    & $VenvPython -c 'from zdd.cutover import CutoverOrchestrator' 2>$null
    return $LASTEXITCODE -eq 0
}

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

function Get-InstalledVersion {
    if (-not (Test-Path $LinkPython)) { return $null }
    try {
        $v = & $LinkPython -c 'from importlib.metadata import version; print(version("agent-index"))' 2>$null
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
        $x = if ($i -lt $ta.Count) { $ta[$i] } else { 0 }
        $y = if ($i -lt $tb.Count) { $tb[$i] } else { 0 }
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
        if ($SelectedWheelReplacement) { return }
        if ($Force) {
            Write-Warn "Downgrade $installed -> $source forced (-Force / AGENT_INDEX_ALLOW_DOWNGRADE)"
            return
        }
        Write-Fail "Refusing to downgrade agent-index: installed $installed > source $source"
        exit 1
    }
}

function Remove-ConsoleTrampolines {
    param([Parameter(Mandatory)][string]$VenvDir)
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

function Deploy-SetupGatedBinstub {
    param([string]$PayloadRoot = '')
    $publicationMutex = Enter-IndexStampLock -Scope 'Publish'
    try {
    Assert-SourceRuntime
    if (-not (Test-IndexPublicationFresh -Version $SrcVersion -AllowDowngrade $Force)) {
        Write-Skip 'Newer runtime or stamp superseded launcher publication'
        return
    }
    if ($script:SourceRuntimeIdentity) { $PayloadRoot = Publish-SourceSnapshot }
    if (-not $PayloadRoot) {
        $snapshots = [IO.Path]::GetFullPath((Join-Path $InstallDir 'snapshots')).TrimEnd('/\') + [IO.Path]::DirectorySeparatorChar
        $comparison = if ($env:OS -eq 'Windows_NT') { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
        $PayloadRoot = if ([IO.Path]::GetFullPath($PluginDir).StartsWith($snapshots, $comparison)) { $PluginDir } else { $probePayload }
    }
    <# Deploy a stable machine-global redirector to the payload-owned lifecycle
       gate. The gate owns setup consent, runtime readiness, and provisioning. #>
    if (-not (Test-Path $LocalBin)) { New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)

    # Co-deploy the canonical resolvers so every launcher resolves identically
    # (uniform-runtime-resolution, #765).
    $binDir = Join-Path $InstallDir 'bin'
    if (-not (Test-Path $binDir)) { New-Item -ItemType Directory -Path $binDir -Force | Out-Null }
    foreach ($r in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        $rSrc = Join-Path $PSScriptRoot $r
        if (Test-Path $rSrc) { Copy-Item $rSrc (Join-Path $binDir $r) -Force }
    }
    $payloadDirMarker = Join-Path $InstallDir 'payload-dir'
    if ($script:SourceRuntimeIdentity) {
        Publish-SourceRedirects -Snapshot $PayloadRoot
    } else {
        Publish-FileAtomically -Path $payloadDirMarker -Content $PayloadRoot
    }

    $ps1Path = Join-Path $LocalBin 'agent-index.ps1'
    $ps1Content = @'
$_root = Join-Path $env:USERPROFILE '.agent-index'
$_snap = ''
try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_gate = if ($_snap) { Join-Path $_snap 'scripts\runtime-gate.ps1' } else { '' }
if (-not ($_gate -and (Test-Path -LiteralPath $_gate -PathType Leaf))) {
    [Console]::Error.WriteLine('[agent-index] payload lifecycle gate not found. Re-enable the plugin, then retry.')
    exit 127
}
& $_gate @args
exit $LASTEXITCODE
'@
    [System.IO.File]::WriteAllText($ps1Path, $ps1Content, $utf8NoBom)

    $cmdPath = Join-Path $LocalBin 'agent-index.cmd'
    # cmd fallback: delegate to the .ps1 binstub so resolution stays uniform with
    # the canonical resolve-runtime.ps1 chain and self-provisioning is shared.
    $cmdContent = @'
@echo off
setlocal
set "PYTHONUTF8=1"
set "_PS1=%USERPROFILE%\.local\bin\agent-index.ps1"
if not exist "%_PS1%" (echo [agent-index] binstub not found: %_PS1%>&2 & exit /b 127)
where pwsh >nul 2>&1
if %ERRORLEVEL%==0 (pwsh -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*) else (powershell -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*)
exit /b %ERRORLEVEL%
'@
    [System.IO.File]::WriteAllText($cmdPath, $cmdContent, $utf8NoBom)
    Write-Ok "Binstub: $ps1Path (+ .cmd fallback, setup-gated)"
    } finally {
        [void]$publicationMutex.ReleaseMutex(); $publicationMutex.Dispose()
    }
}

function Invoke-IndexUvPipInstall {
    if (-not $script:UvCommand) { throw 'No validated uv executable is available for package installation' }
    $delayVar = Get-Variable -Name IndexMetadata404RetryDelays -Scope Script -ErrorAction SilentlyContinue
    $delays = if ($null -ne $delayVar -and $null -ne $delayVar.Value) { @($delayVar.Value) } else { @(5, 15, 30) }
    $result = Invoke-UvPipInstallResilient -UvCommand $script:UvCommand -Arguments $args
    for ($attempt = 0; $attempt -lt $delays.Count; $attempt++) {
        if ($result.ExitCode -eq 0) { break }
        $text = ($result.Output | Out-String)
        $isMetadata404 = ($text -match '(?i)\.whl\.metadata(?![A-Za-z0-9_])') -and (
            $text -match '(?i)(?:HTTP\s+status(?:\s+client\s+error)?\s*\(?\s*404\b|HTTP\s+404\b|\b404\s+(?:Not\s+Found|Client\s+Error)\b|\bstatus(?:\s+code)?[:=]?\s*404\b)'
        )
        if (-not $isMetadata404) { break }
        $delay = [int]$delays[$attempt]
        $warnMsg = "uv resolution hit a transient HTTP 404 on .whl.metadata (feed ingestion lag) -- retrying in ${delay}s (attempt $($attempt + 1)/$($delays.Count))"
        if (Get-Command Write-Warn -ErrorAction SilentlyContinue) { Write-Warn $warnMsg } else { [Console]::Error.WriteLine($warnMsg) }
        if ($delay -gt 0) { Start-Sleep -Seconds $delay }
        $result = Invoke-UvPipInstallResilient -UvCommand $script:UvCommand -Arguments $args
    }
    $global:LASTEXITCODE = $result.ExitCode
    return $result.Output
}

function Test-IndexVenv {
    param([string]$Dir, [string]$Python)
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $Dir 'pyvenv.cfg') -PathType Leaf)) { return $false }
    $result = Invoke-NativeCapture {
        & $Python -I -B -c 'import sys; print(sys.prefix); print(int(sys.prefix != sys.base_prefix))'
    }
    $lines = @($result.Output -split '\r?\n')
    if ($result.ExitCode -ne 0 -or $lines.Count -ne 2 -or $lines[1] -ne '1') { return $false }
    $comparison = if ($env:OS -eq 'Windows_NT') { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
    return [string]::Equals([IO.Path]::GetFullPath($lines[0]).TrimEnd('/\'),
        [IO.Path]::GetFullPath($Dir).TrimEnd('/\'), $comparison)
}

function New-IndexVenv {
    param([string]$Dir, [string]$Python, [string]$PythonCmd,
        [bool]$PreferSignedPython = $true)
    $healthy = Test-IndexVenv -Dir $Dir -Python $Python
    if (-not $script:UvCommand -or -not [IO.Path]::IsPathRooted($script:UvCommand) -or
        -not (Test-Path -LiteralPath $script:UvCommand -PathType Leaf)) {
        if ($healthy) { return $true }
        Write-Warn 'Runtime construction requires the selected uv executable'
        return $false
    }
    $bootstrap = Join-Path (Split-Path -Parent $script:InstallerDependencyPolicy) 'bootstrap-uv.ps1'
    if (-not (Test-Path -LiteralPath $bootstrap -PathType Leaf)) {
        throw 'Managed runtime construction requires the selected installer bootstrap assets'
    }
    . $bootstrap
    $selectedUvCommand = $script:UvCommand
    $childEnvironment = Get-UvBootstrapEnvironment
    $childEnvironment.UV_CONFIG_FILE = $null
    $childEnvironment.UV_NO_CONFIG = '1'
    function Invoke-IndexRuntimeUv {
        param([Parameter(ValueFromRemainingArguments)][string[]]$UvArguments)
        $diagnostic = ''
        $output = Invoke-Hidden -FilePath $selectedUvCommand -ArgList $UvArguments `
            -Environment $childEnvironment -ErrorOutput ([ref]$diagnostic) `
            -CaptureEncoding ([Text.UTF8Encoding]::new($false))
        $code = $LASTEXITCODE
        if ($output) { $output }
        if ($diagnostic) { $diagnostic }
        $global:LASTEXITCODE = $code
    }
    # Closed-wheel Python has already passed its independent profile admission.
    $signedBase = if ($WheelProfile) { $PythonCmd }
        elseif ($PreferSignedPython -and $env:OS -eq 'Windows_NT') {
            Get-InstallerManagedSignedBasePython -UvCommand Invoke-IndexRuntimeUv -PythonVersion '3.12'
        } else { $null }
    if ($WheelProfile -and -not $signedBase) { return $false }
    $unsigned = $false
    if ($signedBase -and -not $WheelProfile -and (Test-Path -LiteralPath $Python)) {
        $unsigned = (Get-AuthenticodeSignature $Python).Status -ne 'Valid'
    }
    if ($healthy -and -not $unsigned) { return $true }
    Write-Step "Building healthy runtime venv: $Dir"
    # The versioned construction owner retains partial-slot receipts and cleanup.
    if ($signedBase) {
        $diagnostic = ''
        [void](Invoke-Hidden -FilePath $signedBase -ArgList @('-I', '-B', '-m', 'venv', '--copies', $Dir) `
            -Environment $childEnvironment -ErrorOutput ([ref]$diagnostic))
        $code = $LASTEXITCODE
        if (Test-IndexVenv -Dir $Dir -Python $Python) { return $true }
        Write-Warn "Selected-Python venv is unusable (exit $code): $diagnostic"
        if ($WheelProfile -or $Dir -eq $VenvDir) { return $false }
    }
    $result = Invoke-UvVenvResilient -UvCommand Invoke-IndexRuntimeUv -VenvDir $Dir `
        -Arguments @('--python', '3.12', '--managed-python', '--no-project', '--allow-existing')
    if ($result.ExitCode -eq 0 -and (Test-IndexVenv -Dir $Dir -Python $Python)) { return $true }
    Write-Warn "uv venv failed health validation (exit $($result.ExitCode)): $($result.Output)"
    return $false
}

function Test-IndexServerVenv {
    param([string]$Dir, [string]$Python)
    if (-not (Test-IndexVenv -Dir $Dir -Python $Python)) { return $false }
    $health = Invoke-NativeCapture {
        & $Python -I -B -c 'import fastapi, uvicorn, numpy, pyarrow, lancedb; import agent_index.server'
    }
    if ($health.ExitCode -ne 0) {
        Write-Warn "Server venv failed host dependency health validation: $($health.Output)"
        return $false
    }
    $cliHealth = Invoke-NativeCapture { & $Python -I -B -m agent_index --help }
    if ($cliHealth.ExitCode -ne 0) {
        Write-Warn "Server venv failed CLI health validation: $($cliHealth.Output)"
        return $false
    }
    return (Test-RuntimeOrigin -Python $Python -Slot $Dir)
}

function Install-ServerVenv {
    <# Required host-only sibling runtime, matching config.server_venv_python().
       New-IndexVenv keeps signed-Python/SSH policy consistent across runtimes.
       Failures return false so the primary installer refuses activation. #>
    param(
        [Parameter(Mandatory)][string]$InstallRole,
        [Parameter(Mandatory)][AllowNull()][string]$PythonCmd
    )
    if ($InstallRole -ne 'host') {
        Write-Skip 'Server venv: skipped (client role never runs the service)'
        return $true
    }

    $serverVenvDir = Join-Path $VenvDir 'server'
    $serverVenvPython = Join-Path $serverVenvDir 'Scripts\python.exe'
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
    if (Get-Command Write-Step -ErrorAction SilentlyContinue) { Write-Step 'Server venv: preparing virtual environment' }
    try {
    if (-not (New-IndexVenv -Dir $serverVenvDir -Python $serverVenvPython -PythonCmd $PythonCmd)) {
            Write-Warn "Server venv creation failed -- $serverVenvPython not found"
            return $false
    }
    } catch [System.IO.IOException], [System.UnauthorizedAccessException], [System.Management.Automation.RuntimeException] {
        Write-Warn "Server venv repair failed: $($_.Exception.Message)"
        return $false
    }

    if (Get-Command Write-Step -ErrorAction SilentlyContinue) { Write-Step 'Server venv: installing vendored libraries' }
    foreach ($libName in @('zdd', 'agent-procutil', 'dropin-registry')) {
        $libDir = Resolve-VendoredLib -LibName $libName
        if (-not $libDir) {
            Write-Warn "Server venv dependency source is missing: $libName"
            return $false
        }
        if ($script:UvCommand) {
            Invoke-IndexUvPipInstall --python $serverVenvPython "$libDir" --quiet | Out-Null
        } else {
            & $serverVenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $serverVenvPython "$libDir" 2>&1 | Out-Null
        }
        if ($LASTEXITCODE -ne 0) {
            Write-Warn "Server venv $libName install failed (exit $LASTEXITCODE)"
            return $false
        }
    }
    Remove-ConsoleTrampolines -VenvDir $serverVenvDir

    if (Get-Command Write-Step -ErrorAction SilentlyContinue) { Write-Step 'Server venv: installing [store,server] dependencies' }
    $serverPkgSpec = "$PluginDir[store,server]"
    if ($script:UvCommand) {
        $srvOut = Invoke-IndexUvPipInstall --python $serverVenvPython $serverPkgSpec | Out-String
    } else {
        $srvOut = & $serverVenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $serverVenvPython $serverPkgSpec 2>&1 | Out-String
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Warn 'Server venv package install failed'
        Write-Host $srvOut
        return $false
    }
    Remove-ConsoleTrampolines -VenvDir $serverVenvDir
    if (Get-Command Write-Step -ErrorAction SilentlyContinue) { Write-Step 'Server venv: validating host health' }
    if (-not (Test-IndexServerVenv -Dir $serverVenvDir -Python $serverVenvPython)) {
        Write-Warn 'Server venv failed complete host health validation'
        return $false
    }
    Write-Ok "Server venv provisioned: $serverVenvDir"
    return $true
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

function Install-Runtime {
    Assert-SourceRuntime
    if (Get-Variable -Name SourceRuntimeIdentity -Scope Script -ValueOnly -ErrorAction SilentlyContinue) {
        [void](Publish-SourceSnapshot)
    }
    if (-not (Test-Path $PkgSrcDir)) { Write-Fail "Package source not found at $PkgSrcDir"; exit 1 }
    $pythonCmd = Get-BootstrapPython -ExternalOnly
    if (-not $pythonCmd) { Write-Fail 'No usable Python 3.11+ for source/construction helpers'; exit 1 }
    Write-Ok "Python: $pythonCmd"

    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    Write-Ok "Directories: $InstallDir"
    $script:UvCommand = Get-IndexUv
    if (-not $script:UvCommand) { Write-Fail 'Runtime installation requires uv'; exit 1 }

    $buildMutex = Enter-IndexBuildLock -VenvPath $VenvDir
    try {
    Assert-SourceRuntime
    [void](Invoke-VersionedSlotClean)
    if (-not $script:RuntimeConstructionReuse) {
    $preparationMutex = Enter-IndexStampLock -Scope 'Publish'
    try {
    if (-not (Test-IndexPublicationFresh -Version $SrcVersion -AllowDowngrade $Force)) {
        Write-Skip 'Newer runtime or stamp superseded runtime preparation'
        return
    }
    # Detach an invalid active marker before any rebuild. If provisioning fails
    # later, no success-shaped current-version pointer remains.
    $activeMarker = Join-Path $InstallDir 'current-version'
    $activeVersion = ''
    try { $activeVersion = ([IO.File]::ReadAllText($activeMarker)).Trim() } catch {}
    if ($VersionedRuntime -and $activeVersion) {
        $activeDir = Join-Path (Join-Path $InstallDir 'versions') $activeVersion
        $activePython = Join-Path $activeDir 'Scripts\python.exe'
        $activeReady = $false
        if (Test-Path -LiteralPath $activePython -PathType Leaf) {
            & $activePython -B (Join-Path $PSScriptRoot 'versioned_runtime.py') --root $InstallDir --link-name '.venv' is-complete $activeVersion *> $null
            if ($LASTEXITCODE -eq 0) {
                $activeReady = Test-RuntimeOrigin `
                    -Python $activePython `
                    -Slot (Join-Path (Join-Path $InstallDir 'versions') $activeVersion)
            }
        }
        if (-not $activeReady) {
            try { Invoke-Stop | Out-Null } catch {}
            Remove-Item -LiteralPath $activeMarker -Force -ErrorAction SilentlyContinue
            $lkgPath = Join-Path $InstallDir 'last-known-good'
            $lkgVersion = ''
            try { $lkgVersion = ([IO.File]::ReadAllText($lkgPath)).Trim() } catch {}
            if ($lkgVersion -ceq $activeVersion) {
                Remove-Item -LiteralPath $lkgPath -Force -ErrorAction SilentlyContinue
            }
            Write-Warn "Detached invalid active runtime marker for versions/$activeVersion"
        }
    }

    } finally {
        [void]$preparationMutex.ReleaseMutex(); $preparationMutex.Dispose()
    }

    if (-not (Test-Path -LiteralPath $VenvPython)) { Invoke-VersionedSlotClean }
    if (-not (New-IndexVenv -Dir $VenvDir -Python $VenvPython -PythonCmd $pythonCmd)) {
        Write-Fail "Runtime venv failed health validation: $VenvDir"; exit 1
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'

    # zdd (zero-downtime cutover primitives: routing table + orchestrator).
    $ZddDir = Resolve-Zdd
    if ($ZddDir) {
        if ($script:UvCommand) {
            $zddOut = Invoke-IndexUvPipInstall --python $VenvPython "$ZddDir" --reinstall-package agent-zdd --refresh-package agent-zdd --quiet
        } else {
            $zddOut = & $VenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython "$ZddDir" 2>&1
        }
        if ($LASTEXITCODE -ne 0) {
            $ErrorActionPreference = $prevEAP
            Write-Fail "zdd install failed (exit $LASTEXITCODE)"
            if ($zddOut) { Write-Host ($zddOut | Out-String) }
            exit 1
        }
    } elseif (Test-ZddInstalled) {
        Write-Skip 'zdd already installed in venv (marketplace layout)'
    } else {
        Write-Fail 'Cannot locate zdd library. Reinstall the agent-index plugin from the marketplace (copilot plugin install agent-index@copilot-extensions), then rerun this installer.'
        exit 1
    }

    # agent-procutil is a `uv`-editable canonical reference in a dev
    # checkout (vendor-pointer-generalization effort: no local copy at
    # all) and not on PyPI -- pre-install it the same way as zdd above, so
    # the non-uv (bare-pip) fallback below can still resolve it.
    $ProcutilDir = Resolve-VendoredLib -LibName 'agent-procutil'
    if ($ProcutilDir) {
        if ($script:UvCommand) {
            $procutilOut = Invoke-IndexUvPipInstall --python $VenvPython "$ProcutilDir" --reinstall-package agent-procutil --refresh-package agent-procutil --quiet
        } else {
            $procutilOut = & $VenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython "$ProcutilDir" 2>&1
        }
        if ($LASTEXITCODE -ne 0) {
            $ErrorActionPreference = $prevEAP
            Write-Fail "agent-procutil install failed (exit $LASTEXITCODE)"
            if ($procutilOut) { Write-Host ($procutilOut | Out-String) }
            exit 1
        }
    }
    Remove-ConsoleTrampolines -VenvDir $VenvDir
    $DropinDir = Resolve-VendoredLib -LibName 'dropin-registry'
    if (-not $DropinDir) { Write-Fail 'Cannot locate dropin-registry dependency source'; exit 1 }
    if ($script:UvCommand) {
        Invoke-IndexUvPipInstall --python $VenvPython "$DropinDir" --quiet | Out-Null
    } else {
        & $VenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython "$DropinDir" 2>&1 | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { Write-Fail 'dropin-registry install failed'; exit 1 }
    # Both roles have a light primary CLI. Only a host receives a complete
    # sibling service runtime; the durable embedding engine remains explicit.
    $installRole = Get-RequiredRuntimeRole
    $pkgSpec = "$PluginDir"
    if ($env:OS -eq 'Windows_NT') {
        $driverPackages = @()
        foreach ($name in @('zdd', 'agent-procutil', 'single-instance-lease', 'update-driver')) {
            $source = Resolve-VendoredLib -LibName $name
            if (-not $source) { throw "Native installer driver dependency source is unavailable: $name" }
            $driverPackages += $source
        }
        if ($script:UvCommand) {
            Invoke-IndexUvPipInstall --python $VenvPython @driverPackages --quiet | Out-Null
        } else {
            & $VenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython @driverPackages 2>&1 | Out-Null
        }
        if ($LASTEXITCODE -ne 0) { throw 'Native installer driver dependencies failed provisioning' }
        $pkgSpec = "$PluginDir[native-installer]"
    }
    if ($script:UvCommand) {
        $out = Invoke-IndexUvPipInstall --python $VenvPython $pkgSpec | Out-String
    } else {
        $out = & $VenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython $pkgSpec 2>&1 | Out-String
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Fail 'Failed to install agent-index package into venv'
        Write-Host $out
        $ErrorActionPreference = $prevEAP
        exit 1
    }
    $ErrorActionPreference = $prevEAP
    Remove-ConsoleTrampolines -VenvDir $VenvDir
    Write-Ok 'Package installed: agent-index'

    if (-not (Install-ServerVenv -InstallRole $installRole -PythonCmd $pythonCmd)) {
        Write-Fail 'Required host runtime failed provisioning -- not activating'
        exit 1
    }

    }

    $prevVersion = ''
    if ($script:RuntimeConstructionReuse) {
        $reuseRole = Get-RequiredRuntimeRole
        if ($reuseRole -eq 'host') {
            $serverDir = Join-Path $VenvDir 'server'
            $serverPython = if ($env:OS -eq 'Windows_NT') {
                Join-Path $serverDir 'Scripts\python.exe'
            } else { Join-Path $serverDir 'bin/python3' }
            if (-not (Test-IndexServerVenv -Dir $serverDir -Python $serverPython)) {
                throw 'Completed runtime lacks its required host service closure; select a distinct complete generation'
            }
        }
    }
    if ($VersionedRuntime) {
        $prevVersion = Get-VersionedCurrent
        $prevEAP = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        $slotOk = Test-RuntimeOrigin -Python $VenvPython -Slot $VenvDir
        if ($slotOk) {
            $cliHealth = Invoke-NativeCapture { & $VenvPython -I -B -m agent_index --help }
            $slotOk = $cliHealth.ExitCode -eq 0
            if (-not $slotOk) { Write-Warn "Runtime CLI failed health validation: $($cliHealth.Output)" }
        }
        $ErrorActionPreference = $prevEAP
        if (-not $slotOk) {
            Write-Fail "Fresh runtime slot failed its health gate (versions/$SrcVersion) -- not activating"
            exit 1
        }
        if (-not (Invoke-VersionedMarkComplete)) { exit 1 }
        & $VenvPython -B (Join-Path $PSScriptRoot 'versioned_runtime.py') --root $InstallDir --link-name '.venv' is-complete $SrcVersion *> $null
        if ($LASTEXITCODE -ne 0) {
            Write-Fail "Runtime completion marker was not published for versions/$SrcVersion -- not activating"
            exit 1
        }
    }

    if (-not (Publish-IndexRuntime)) {
        if ($script:RuntimePublicationSuperseded) { return }
        exit 1
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $importOk = Test-RuntimeOrigin -Python $LinkPython -Slot $LinkDir
    $ErrorActionPreference = $prevEAP
    if ($importOk) { Write-Ok 'Verification: module imports successfully' }
    else { Write-Fail 'Verification: module import failed'; exit 1 }

    if ($VersionedRuntime) { Invoke-VersionedGc -KeepPrev $prevVersion }
    } finally {
        [void]$buildMutex.ReleaseMutex(); $buildMutex.Dispose()
    }
}

function Write-Manifest {
    $sourcePath = $env:COPILOT_PLUGIN_STAGED_FROM
    $gitInfo = { param($path) Get-GitInfo -Path (Split-Path $path) }
    $extra = @{}
    if ($NativeWheelSelection) { $extra['runtime_version'] = $SrcVersion }
    if ($script:SourceRuntimeIdentity) {
        if (-not $sourcePath) { $sourcePath = $PluginDir }
        $PluginDir = Join-Path (Join-Path $InstallDir 'snapshots') $SrcVersion
        $ScriptDir = Join-Path $PluginDir 'scripts'
        Assert-SourceRuntime
        $identity = $script:SourceRuntimeIdentity | ConvertFrom-Json
        $extra = @{ runtime_version = $identity.runtime_version; runtime_source = $identity.runtime_source }
        $gitInfo = { param($path) @{commit=$identity.runtime_source.source_commit; branch=$null; dirty=$false} }
    } else { Assert-SourceRuntime }
    Write-DeployManifest -Service 'agent-index' -Plugin 'agent-index' `
        -InstallPath $InstallDir -PluginPath $PluginDir -VenvPath $LinkDir `
        -SourcePathOverride $sourcePath `
        -GetSourceKind { param($path) Get-SourceKind -PluginPath $path } `
        -GetGitInfo $gitInfo `
        -VersionOverride $PackageVersion -AdditionalFields $extra
}

function Get-MachineRole {
    # Explicit machine-level role used by bare management calls and to preserve
    # an already-configured host runtime during updates from another repo.
    if ($env:AGENT_INDEX_ROLE) {
        $r = ($env:AGENT_INDEX_ROLE).Trim().ToLower()
        if ($r -in @('host', 'client')) { return $r }
    }
    $cfg = if ($env:AGENT_INDEX_CONFIG) {
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $env:AGENT_INDEX_CONFIG
        )
    } else {
        if ($env:AGENT_INDEX_CONFIG_ROOT) { Join-Path $env:AGENT_INDEX_CONFIG_ROOT 'config.yaml' }
        else { Join-Path $InstallDir 'config.yaml' }
    }
    if (Test-Path $cfg) {
        $rm = Select-String -Path $cfg -Pattern '^\s*(?:role|engine)\s*:\s*"?([A-Za-z]+)"?' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($rm) {
            $r = $rm.Matches[0].Groups[1].Value.ToLower()
            if ($r -in @('host', 'client')) { return $r }
            if ($r -in @('engine', 'server', 'indexer')) { return 'host' }
            if ($r -in @('none', 'consumer')) { return 'client' }
        }
    }
    return 'unconfigured'
}

function Get-RequiredRuntimeRole {
    # Repository client routing does not withdraw machine-wide hosting capability.
    $machineRole = Get-MachineRole
    if ($machineRole -eq 'host') { return 'host' }
    $role = Get-ActivationRole
    if ($role -eq 'unconfigured') { return $machineRole }
    return $role
}

function Get-ActivationRole {
    # Session/install activation is repo-scoped. A checked-out repository must
    # explicitly designate its indexer(s); no designation means unconfigured,
    # regardless of another repo's machine-global host role.
    $repoRoot = if ($env:AGENT_INDEX_REPO) {
        [IO.Path]::GetFullPath($env:AGENT_INDEX_REPO)
    } else {
        $previousPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $candidate = @(& git rev-parse --show-toplevel 2>$null)
            if ($LASTEXITCODE -eq 0 -and $candidate.Count -gt 0) {
                ("$($candidate[-1])").Trim()
            } else {
                ''
            }
        } finally {
            $ErrorActionPreference = $previousPreference
        }
    }
    if (-not $repoRoot) { return Get-MachineRole }
    $me = if ($env:AGENT_INDEX_MACHINE) {
        $env:AGENT_INDEX_MACHINE.Trim().ToLower()
    } else {
        [Environment]::MachineName.Trim().ToLower()
    }
    $python = Get-BootstrapPython
    if (-not $python) { throw 'Activation role requires the prepared managed bootstrap Python' }
    $resolver = Join-Path $PSScriptRoot 'resolve-activation-role.py'
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $role = (& $python -I -B -X utf8 $resolver --repo $repoRoot --machine $me 2>$null |
            Select-Object -Last 1)
        $resolverExitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($resolverExitCode -ne 0) {
        Write-Warn 'Activation role resolver failed -- leaving this repository unconfigured'
        return 'unconfigured'
    }
    $role = ("$role").Trim().ToLower()
    return $(if ($role -in @('host', 'client')) { $role } else { 'unconfigured' })
}

function Test-EnginePort {
    # Match _default_engine_port() and docs/configuration.md across launchers.
    $eh = '127.0.0.1'; $ep = 8421
    if (-not [string]::IsNullOrWhiteSpace($env:AGENT_INDEX_ENGINE_HOST)) {
        $eh = $env:AGENT_INDEX_ENGINE_HOST.Trim()
    } elseif (-not [string]::IsNullOrWhiteSpace($env:AGENT_INDEX_HOST)) {
        $eh = $env:AGENT_INDEX_HOST.Trim()
    }
    $currentPort = $env:AGENT_INDEX_ENGINE_PORT
    $legacyPort = $env:AGENT_INDEX_PORT
    if (-not [string]::IsNullOrWhiteSpace($currentPort)) {
        $candidate = 0
        if ($currentPort -match '^\s*([0-9]{1,5})\s*$' -and
            [int]::TryParse($Matches[1], [ref]$candidate) -and
            $candidate -ge 1 -and $candidate -le 65535) {
            $ep = $candidate
        }
    } elseif (-not [string]::IsNullOrWhiteSpace($legacyPort)) {
        $candidate = 0
        if ($legacyPort -match '^\s*([0-9]{1,5})\s*$' -and
            [int]::TryParse($Matches[1], [ref]$candidate) -and
            $candidate -ge 1 -and $candidate -le 65535) {
            $ep = $candidate
        }
    }
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $iar = $c.BeginConnect($eh, $ep, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(2000)
        $connected = ($ok -and $c.Connected)
        $c.Close()
        return $connected
    } catch { return $false }
}

function Install-Engine {
    param([switch]$Upgrade)
    if ($env:AGENT_INDEX_NO_ENGINE_DEPS -eq '1') {
        Write-Skip 'Engine runtime skipped (AGENT_INDEX_NO_ENGINE_DEPS=1)'
        return $false
    }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython -ExternalOnly
    if (-not $py) { throw 'Engine construction requires a bootstrap Python interpreter' }
    if ((Test-Path (Join-Path $EngineHome 'current-version')) -or
        (Test-Path (Join-Path $EngineHome 'last-known-good'))) {
        $selected = & $py -I -B $vr --root $EngineHome resolve-python
        if ($LASTEXITCODE -eq 0 -and $selected -and -not $Upgrade) {
            $script:EngineVenvPython = "$selected".Trim()
            $script:EngineVenv = Split-Path (Split-Path $script:EngineVenvPython)
            Write-Skip "Completed engine runtime preserved: $EngineVenv"
            return $true
        }
    }
    $script:UvCommand = Get-IndexUv
    if (-not $script:UvCommand) { Write-Warn 'Engine installation requires uv'; return $false }
    $engineVersion = $SrcVersion
    if ($Upgrade) { $engineVersion += '.repair-' + [guid]::NewGuid().ToString('N') }
    $script:EngineVenv = Join-Path $EngineHome "versions\$engineVersion"
    $script:EngineVenvPython = Join-Path $EngineVenv 'Scripts\python.exe'
    $buildMutex = Enter-IndexBuildLock -VenvPath $EngineVenv
    try {
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I -B $vr --root $EngineHome construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical engine construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $payloadHash = Get-PayloadHash
    $reuse = Start-RuntimeConstruction -Python $py -Helper $vr -Root $EngineHome `
        -Version $engineVersion -PayloadHash $payloadHash -LinkName '.venv'
    if (-not $reuse) {
    $pythonCmd = Get-BootstrapPython -ExternalOnly
    if (-not $pythonCmd) { Write-Warn 'No usable Python 3.11+ -- cannot provision engine runtime'; return $false }

    Write-Host "  ...    $(if ($Upgrade) { 'Updating' } else { 'Provisioning' }) durable engine runtime (torch stack) -- may take a while" -ForegroundColor DarkGray
    if (-not (Test-Path $EngineHome)) { New-Item -ItemType Directory -Path $EngineHome -Force | Out-Null }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    if (-not (New-IndexVenv -Dir $EngineVenv -Python $EngineVenvPython -PythonCmd $pythonCmd -PreferSignedPython $false)) {
        $ErrorActionPreference = $prevEAP
        Write-Warn "Engine venv creation failed -- $EngineVenvPython not found"
        return $false
    }

    # zdd is a declared dependency of agent-index but is not on PyPI -- install it
    # from the vendored lib first so pip can satisfy the requirement.
    $ZddDir = Resolve-Zdd
    if ($ZddDir) {
        if ($script:UvCommand) {
            Invoke-IndexUvPipInstall --python $EngineVenvPython "$ZddDir" --reinstall-package agent-zdd --refresh-package agent-zdd --quiet |
                ForEach-Object { Write-Host "  ...    $_" -ForegroundColor DarkGray }
        } else {
            & $EngineVenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $EngineVenvPython "$ZddDir" 2>&1 |
                ForEach-Object { Write-Host "  ...    $_" -ForegroundColor DarkGray }
        }
        if ($LASTEXITCODE -ne 0) {
            $ErrorActionPreference = $prevEAP
            Write-Warn 'Engine zdd install failed'; return $false
        }
    }

    # Local libraries remain source-attributable; all external dependencies
    # resolve through the same configured-feed seasoning policy.
    $engRc = 0
    $ProcutilDir = Resolve-VendoredLib -LibName 'agent-procutil'
    if ($ProcutilDir) {
        if ($script:UvCommand) {
            Invoke-IndexUvPipInstall --python $EngineVenvPython "$ProcutilDir" --reinstall-package agent-procutil --refresh-package agent-procutil --quiet |
                ForEach-Object { Write-Host "  ...    $_" -ForegroundColor DarkGray }
        } else {
            & $EngineVenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $EngineVenvPython "$ProcutilDir" 2>&1 |
                ForEach-Object { Write-Host "  ...    $_" -ForegroundColor DarkGray }
        }
        $engRc = $LASTEXITCODE
    }

    # agent-index-engine (plugins/agent-index/server/) -- a SEPARATE, independently
    # installable program that owns the heavy embedding stack, into the DURABLE
    # venv only. It depends on the light `agent-index` base package (index_config,
    # engine.generation, engine.client) -- installed first, exactly like the zdd
    # pre-install above. Keep the base source in the engine transaction too:
    # isolated dependency resolution and --upgrade cannot resolve it on PyPI.
    #
    # A selected CUDA feed must also resolve and season its transitive graph.
    $torchIdx = $env:AGENT_INDEX_TORCH_INDEX
    $engOut = @()
    if ($engRc -ne 0) {
        # agent-procutil's own preinstall above already failed -- skip the
        # rest of the engine install rather than risk silently accepting a
        # stale copy already present in a preserved engine venv.
    } elseif ($script:UvCommand) {
        $baseOut = Invoke-IndexUvPipInstall --python $EngineVenvPython "$PluginDir"
        $engRc = $LASTEXITCODE
        $engOut = @($baseOut)
        if ($engRc -eq 0) {
            $pipArgs = @('--python', $EngineVenvPython, "$PluginDir", "$PluginDir\server")
            if ($Upgrade) { $pipArgs += '--upgrade' }
            $srvOut = Invoke-IndexUvPipInstall @pipArgs
            $engRc = $LASTEXITCODE
            $engOut += @($srvOut)
        }
        if ($engRc -eq 0 -and $torchIdx) {
            Write-Host "  ...    Resolving CUDA torch and dependencies from the configured CUDA wheel index" -ForegroundColor DarkGray
            $torchOut = Invoke-IndexUvPipInstall --python $EngineVenvPython --index-url $torchIdx  --reinstall-package torch torch
            $engRc = $LASTEXITCODE
            $engOut += @($torchOut)
        }
    } else {
        $baseOut = & $EngineVenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $EngineVenvPython "$PluginDir" 2>&1
        $engRc = $LASTEXITCODE
        $engOut = @($baseOut)
        if ($engRc -eq 0) {
            $pipArgs = @('-I', (Join-Path $PSScriptRoot 'installer_dependency_policy.py'), '--uv', 'uv', '--', '--python', $EngineVenvPython, "$PluginDir", "$PluginDir\server")
            if ($Upgrade) { $pipArgs += '--upgrade' }
            $srvOut = & $EngineVenvPython @pipArgs 2>&1
            $engRc = $LASTEXITCODE
            $engOut += @($srvOut)
        }
        if ($engRc -eq 0 -and $torchIdx) {
            Write-Host "  ...    Resolving CUDA torch and dependencies from the configured CUDA wheel index" -ForegroundColor DarkGray
            $torchOut = & $EngineVenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $EngineVenvPython --index-url $torchIdx --reinstall-package torch torch 2>&1
            $engRc = $LASTEXITCODE
            $engOut += @($torchOut)
        }
    }
    $ErrorActionPreference = $prevEAP
    if ($engRc -ne 0) {
        Write-Warn 'Engine runtime install failed (torch stack) -- light service unaffected; provision later with the "engine" action'
        Write-Host ($engOut | Out-String)
        return $false
    }
    & $EngineVenvPython -I -c 'import torch, agent_index, agent_index_engine.app'
    if ($LASTEXITCODE -ne 0) { Write-Warn 'Engine venv built but isolated imports failed'; return $false }
    if ((Get-PayloadHash) -ne $payloadHash) { throw 'Engine payload changed during construction' }
    Complete-RuntimeConstruction -PayloadHash $payloadHash
    }
    foreach ($name in @('versioned_runtime_leases.py', 'versioned_runtime_construction.py', 'versioned_runtime_source.py', 'versioned_runtime_publication.py', 'versioned_runtime.py')) {
        Publish-FileAtomically -Path (Join-Path $EngineHome $name) `
            -Content ([IO.File]::ReadAllText((Join-Path $PSScriptRoot $name)))
    }
    & $py -I -B $vr --root $EngineHome --link-name '.venv' activate $engineVersion --no-link | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'Completed engine runtime activation failed' }
    Write-Ok "Engine runtime $(if ($Upgrade) { 'updated' } else { 'provisioned' }) (durable venv): $EngineVenv"
    return $true
    } finally {
        try {
            if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') { Stop-RuntimeConstruction }
        } finally {
            [void]$buildMutex.ReleaseMutex(); $buildMutex.Dispose()
        }
    }
}

function Get-IndexPythonCacheArgs {
    param([Parameter(Mandatory)][string]$Root, [string]$Python)
    if (-not [IO.Path]::IsPathRooted($Root) -or
        ($env:OS -eq 'Windows_NT' -and
         $Root -notmatch '^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+(?:[\\/]|$))')) {
        throw 'Python cache requires an absolute owned runtime root'
    }
    if ($Python) {
        try {
            $selected = & $Python -I -B -X utf8 -c "import json,sys; from agent_procutil.python_cache import POLICY_VERSION,policy_arguments; print(json.dumps(policy_arguments(sys.argv[1],runtime=sys.executable) if POLICY_VERSION==2 else ['-B']))" $Root 2>$null
            if ($LASTEXITCODE -eq 0 -and @($selected).Count -eq 1) {
                $candidate = ConvertFrom-Json -InputObject ([string]$selected)
                if ($candidate.Count -eq 2 -and $candidate[0] -ceq '-X' -and
                    $candidate[1] -is [string] -and $candidate[1].StartsWith('pycache_prefix=') -and
                    $candidate[1].Length -gt 15 -and $candidate[1] -notmatch "[`r`n]" -and
                    $candidate[1].IndexOf([char]0) -lt 0) { return $candidate }
            }
        } catch {}
    }
    return @('-B')
}

function Restart-EngineDaemon {
    # Restart the engine daemon so a freshly-updated durable venv is loaded. This
    # is the ONE place a restart is intended -- the explicit engine-runtime update
    # path, decoupled from the service `update` (which must never bounce the engine).
    if ($NoService) { Write-Skip 'Engine daemon restart skipped (-NoService)'; return }
    if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine start is held'; return }
    # If the operator opted into the advanced task tier, bounce the task; otherwise
    # restart the detached engine user-mode (NO scheduled task, NO elevation).
    if ($null -ne $script:IndexObservedTasks[$EngineTaskName]) {
        if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine restart is held'; return }
        Assert-IndexTaskOwned -Name $EngineTaskName -Observed $script:IndexObservedTasks[$EngineTaskName]
        Stop-ScheduledTask -TaskPath '\' -TaskName $EngineTaskName -ErrorAction Stop
        Start-Sleep -Seconds 1
        if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine restart is held'; return }
        Assert-IndexTaskOwned -Name $EngineTaskName -Observed $script:IndexObservedTasks[$EngineTaskName]
        Start-ScheduledTask -TaskPath '\' -TaskName $EngineTaskName -ErrorAction Stop
        Write-Ok "Engine daemon restarted via task: $EngineTaskName"
    } elseif (Test-Path $EngineVenvPython) {
        # As in ensure, the current primary CLI manages the independently
        # selected engine interpreter; an engine-only install is not a manager.
        $managementUv = $null
        $managePy = Get-ActiveSlotPython -SelectedUv ([ref]$managementUv)
        if (-not (Test-Path $managePy)) {
            throw 'Primary index runtime not installed -- explicitly install it before restarting the engine; engine runtime preserved'
        }
        $cacheArgs = @(Get-IndexPythonCacheArgs -Root $InstallDir -Python $managePy)
        if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine restart is held'; return }
        $previousUv = $env:AGENT_INDEX_UV
        try {
            $env:AGENT_INDEX_UV = $managementUv
            & $managePy -I @cacheArgs -X utf8 -m agent_index engine stop 2>&1 | Out-Host
            if ($LASTEXITCODE -ne 0) { throw 'Primary index runtime failed to stop the engine' }
            Start-Sleep -Seconds 1
            if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine restart is held'; return }
            & $managePy -I @cacheArgs -X utf8 -m agent_index engine start --strict 2>&1 | Out-Host
            if ($LASTEXITCODE -ne 0) { throw 'Primary index runtime failed to restart the engine' }
        } finally { $env:AGENT_INDEX_UV = $previousUv }
        Write-Ok 'Engine daemon restarted (user-mode, new engine runtime loaded)'
    } else {
        Write-Skip 'Engine runtime not provisioned -- restart skipped'
    }
}

function Publish-IndexServiceSupport {
    param([Parameter(Mandatory)][string]$Root)
    $uv = if ($WheelProfile) { $WheelUv } else {
        Ensure-Uv -InstallRoot $InstallDir -AcquireIfMissing $false
    }
    if (-not $uv -or -not [IO.Path]::IsPathRooted($uv) -or
        -not [IO.File]::Exists($uv) -or $uv -match '[\r\n\x00]' -or
        $uv -match '[\\/]WindowsApps[\\/]') {
        throw 'Index service publication requires the prepared uv application.'
    }
    $bin = Join-Path $Root 'bin'
    [void][IO.Directory]::CreateDirectory($bin)
    $bootstrap = Split-Path -Parent $script:InstallerDependencyPolicy
    foreach ($name in @('bootstrap-uv.ps1', 'bootstrap-capture.ps1', 'bootstrap-capture.exe',
            'resolve-runtime.ps1', 'service-runtime.ps1')) {
        $directory = if ($name -in @('resolve-runtime.ps1', 'service-runtime.ps1')) {
            $PSScriptRoot
        } else { $bootstrap }
        Publish-FileAtomically -Path (Join-Path $bin $name) -Source (Join-Path $directory $name)
    }
    return $uv
}

function Write-EngineFiles {
    # The engine-local CLI below is foreground-only (task/logon supervision),
    # not the detached launch manager. Ensure/restart use the primary CLI whose
    # imported procutil owns its broker; the engine slot needs no adoption here.
    if (-not (Test-Path $EngineEnvFile)) {
        [System.IO.File]::WriteAllText($EngineEnvFile, "# agent-index engine daemon environment`nAGENT_INDEX_ENGINE_HOST=127.0.0.1`nAGENT_INDEX_ENGINE_PORT=8421`nAGENT_INDEX_PORT=8421`n", $utf8NoBom)
        Write-Ok "Engine env: $EngineEnvFile"
    } else { Write-Skip "Engine env already exists: $EngineEnvFile" }
    $uv = Publish-IndexServiceSupport -Root $EngineHome
    $engLauncher = @"
`$ErrorActionPreference = 'Stop'
`$env:PYTHONUTF8 = '1'
`$env:AGENT_INDEX_ENGINE_HOME = '$($EngineHome -replace "'","''")'
`$envFile = '$($EngineEnvFile -replace "'","''")'
if (Test-Path `$envFile) {
    Get-Content `$envFile | ForEach-Object {
        `$line = `$_.Trim()
        if (`$line -and -not `$line.StartsWith('#') -and `$line.Contains('=')) {
            `$k, `$v = `$line.Split('=', 2)
            [Environment]::SetEnvironmentVariable(`$k.Trim(), `$v.Trim(), 'Process')
        }
    }
}
# Match _default_engine_port() and docs/configuration.md across launchers.
`$currentPort = `$env:AGENT_INDEX_ENGINE_PORT
`$legacyPort = `$env:AGENT_INDEX_PORT
`$resolvedPort = 8421
if (-not [string]::IsNullOrWhiteSpace(`$currentPort)) {
    `$candidate = 0
    if (
        `$currentPort -match '^\s*([0-9]{1,5})\s*$' -and
        [int]::TryParse(`$Matches[1], [ref]`$candidate) -and
        `$candidate -ge 1 -and `$candidate -le 65535
    ) {
        `$resolvedPort = `$candidate
    }
} elseif (-not [string]::IsNullOrWhiteSpace(`$legacyPort)) {
    `$candidate = 0
    if (
        `$legacyPort -match '^\s*([0-9]{1,5})\s*$' -and
        [int]::TryParse(`$Matches[1], [ref]`$candidate) -and
        `$candidate -ge 1 -and `$candidate -le 65535
    ) {
        `$resolvedPort = `$candidate
    }
}
`$env:AGENT_INDEX_ENGINE_PORT = [string]`$resolvedPort
`$env:AGENT_INDEX_PORT = `$env:AGENT_INDEX_ENGINE_PORT
. '$((Join-Path $EngineHome 'bin\service-runtime.ps1') -replace "'","''")' ``
    -Root '$($EngineHome -replace "'","''")' -Uv '$($uv -replace "'","''")' ``
    -LegacyPython '$($EngineVenvPython -replace "'","''")'
& `$IndexServicePython -I -B -X utf8 -m agent_index engine run
exit `$LASTEXITCODE
"@
    [System.IO.File]::WriteAllText($EngineLauncher, $engLauncher, [Text.UTF8Encoding]::new($true))
}

function Remove-LogonAutostart {
    param([Parameter(Mandatory)][string]$Name)
    try {
        if (Get-ItemProperty -Path $RunKey -Name $Name -ErrorAction SilentlyContinue) {
            Remove-ItemProperty -Path $RunKey -Name $Name -ErrorAction Stop
            Write-Ok "Logon auto-start removed (HKCU Run '$Name')"
        }
    } catch {
        Write-Warn "Could not remove logon auto-start '$Name' (HKCU Run): $($_.Exception.Message)"
    }
}

function Invoke-WithEnvFile {
    # Run $Body with $Extra defaults overlaid by the KEY=VALUE lines of $Path
    # (parsed, and taking precedence, exactly as in the logon launchers) in this
    # process's environment, then restore the previous values. The user-mode
    # ensure path then starts a daemon with the same settings its logon launcher
    # would.
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][scriptblock]$Body,
        [hashtable]$Extra = @{}
    )
    $values = [ordered]@{}
    foreach ($k in $Extra.Keys) { $values[$k] = $Extra[$k] }
    if (Test-Path -LiteralPath $Path) {
        foreach ($raw in Get-Content -LiteralPath $Path) {
            $line = $raw.Trim()
            if (-not $line -or $line.StartsWith('#') -or -not $line.Contains('=')) { continue }
            $k, $v = $line.Split('=', 2)
            $values[$k.Trim()] = $v.Trim()
        }
    }
    $saved = @{}
    foreach ($k in $values.Keys) {
        $saved[$k] = [Environment]::GetEnvironmentVariable($k, 'Process')
        [Environment]::SetEnvironmentVariable($k, $values[$k], 'Process')
    }
    try { & $Body }
    finally {
        foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k], 'Process') }
    }
}

# ── Scheduled-task registration: OPT-IN ADVANCED TIER ONLY (never the default) ─
#    The DEFAULT lifecycle is user-mode: the daemon runs as a plain user process,
#    started/kept-alive by `Ensure-Running` (install/update/start) and the
#    explicit `ensure` action -- NO scheduled task, NO elevation. Scheduled
#    tasks are reachable via explicit enabled installation policy or the
#    `register-tasks` action, for boxes
#    that want OS-level AtLogon persistence independent of a Copilot session.
#    (see docs/install-contract.md § Hard rules).
# The installer process is never elevated. When the opt-in task tier IS used,
# task registration is:
#   1. idempotent -- a task already in the desired state is left untouched;
#   2. in-place   -- an existing-but-drifted task is updated with Set-ScheduledTask,
#                    which (unlike Register-ScheduledTask -Force) modifies a task
#                    the user already owns WITHOUT admin -- so the common update
#                    path never elevates, even on boxes that forbid non-admin task
#                    CREATION (as some locked-down machines do);
#   3. create     -- a MISSING task is created with Register-ScheduledTask; if the
#                    machine refuses that without admin we do NOT elevate the
#                    installer -- we warn with remediation and continue.
# The ONLY elevation path is the explicit, opt-in `register-tasks` action, which
# self-elevates ONLY that task-scheduling step -- never install/update, and never
# the start/stop path.

function Test-Elevated {
    try {
        return ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
            ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch { return $false }
}

function Test-TaskElevationOptIn {
    if ($AllowTaskElevation) { return $true }
    $v = $env:AGENT_INDEX_ALLOW_TASK_ELEVATION
    return [bool]($v -and ($v.Trim().ToLower() -notin @('0', 'false', 'no', 'off', '')))
}

function Test-AccessDenied {
    param($ErrorRecord)
    return ("$($ErrorRecord.Exception.Message)" -match '(?i)access is denied' `
            -or $ErrorRecord.Exception -is [UnauthorizedAccessException])
}

function New-TaskSpec {
    # Single source of truth for the user-mode daemon task shape (both service
    # and engine). Defaults to AtLogon Interactive (no elevation); honors
    # per-machine ~/.copilot-extensions/windows-task-policy.json when s4u is opted in.
    param([string]$LauncherPath)
    $logonType = 'Interactive'
    $idxPolicyPath = if ($env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY) {
        $env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY.Trim()
    } elseif ($env:USERPROFILE) {
        Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'windows-task-policy.json'
    } else { '' }
    if ($idxPolicyPath -and (Test-Path -LiteralPath $idxPolicyPath)) {
        $ipItem = Get-Item -LiteralPath $idxPolicyPath -Force -ErrorAction Stop
        if ($ipItem.PSIsContainer -or ($ipItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $ipItem.Length -gt 16384) {
            throw 'Windows task policy must be a bounded ordinary file'
        }
        $ipDoc = [IO.File]::ReadAllText($ipItem.FullName) | ConvertFrom-Json -ErrorAction Stop
        if ($ipDoc.schema -cne 'copilot-extensions.windows-task-policy' -or
            $ipDoc.version -ne 1 -or
            ($ipDoc.version -isnot [int] -and $ipDoc.version -isnot [long])) {
            throw 'Unsupported windows-task-policy document'
        }
        $ipVal = ([string]$ipDoc.logon_type).Trim().ToLowerInvariant()
        if ($ipVal -ceq 's4u') { $logonType = 'S4U' }
        elseif ($ipVal -ceq 'interactive') { $logonType = 'Interactive' }
        else { throw "Unsupported windows-task-policy logon_type: $($ipDoc.logon_type)" }
    }
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    if ($logonType -ceq 'S4U') {
        $trigger = @((New-ScheduledTaskTrigger -AtStartup), (New-ScheduledTaskTrigger -AtLogOn))
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
    } else {
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    }
    @{
        # Launch through conhost --headless so Windows Terminal / the DefTerm
        # handoff cannot surface the daemon as a visible window -- -WindowStyle
        # Hidden alone is ignored by DefTerm (proven pattern; see agent-bridge).
        Action    = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$LauncherPath`""
        Trigger   = $trigger
        Settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        Principal = $principal
    }
}

function Test-TaskCurrent {
    # True when an existing task already matches the desired user-mode shape, so
    # registration can be skipped entirely (no churn, no elevation).
    param($Task, $Spec)
    $t = $Task
    if (-not $t) { return $false }
    $haveLogon = @($t.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' }).Count -gt 0
    if (-not $haveLogon) { return $false }
    if ("$($t.Settings.ExecutionTimeLimit)" -ne "$($Spec.Settings.ExecutionTimeLimit)") { return $false }
    if ([bool]$t.Settings.StartWhenAvailable -ne [bool]$Spec.Settings.StartWhenAvailable) { return $false }
    $ea = @($t.Actions)[0]
    if ($ea.Execute -ne $Spec.Action.Execute) { return $false }
    if (("$($ea.Arguments)").Trim() -ne ("$($Spec.Action.Arguments)").Trim()) { return $false }
    # Principal drift that matters for a user-mode auto-run task: logon type and
    # run level (a task escalated to RunLevel Highest, or flipped to a different
    # logon type, is not "current" and should be normalized in place).
    if ("$($t.Principal.LogonType)" -ne "$($Spec.Principal.LogonType)") { return $false }
    if ("$($t.Principal.RunLevel)" -ne "$($Spec.Principal.RunLevel)") { return $false }
    return $true
}

function Register-UserModeTask {
    <#
      Idempotent, user-mode task registration that never elevates the installer.
      Returns $true when the task ends up in the desired state, else $false.
    #>
    param([Alias('TaskName')][string]$Name, $Spec, [string]$Kind = 'service')
    Initialize-IndexSchedulingPolicy
    if ($script:IndexTaskPolicy -eq 'absent') { throw 'Index task scheduling policy changed to absent' }
    $observed = $script:IndexObservedTasks[$Name]
    # Update an existing task in place (no admin needed for a task the user owns).
    if ($null -ne $observed) {
        Assert-IndexTaskOwned -Name $Name -Observed $observed
        if (-not $observed.Enabled -or -not (Test-IndexStartAllowed -Name $Name)) {
            Write-Skip "Disabled or held task retained without changes: $Name"
            return $true
        }
        $existing = Get-ScheduledTask -TaskPath '\' -TaskName $Name -ErrorAction Stop
        if ("$($existing.State)" -eq 'Disabled') {
            Write-Skip "Disabled task retained without changes: $Name"
            return $true
        }
        if (Test-TaskCurrent -Task $existing -Spec $Spec) {
            Write-Skip "$Kind task already current -- not re-registering: $Name"
            return $true
        }
        try {
            Set-ScheduledTask -TaskPath '\' -TaskName $Name -Action $Spec.Action -Trigger $Spec.Trigger -Settings $Spec.Settings -Principal $Spec.Principal -ErrorAction Stop | Out-Null
            Write-Ok "$Kind task updated in place: $Name"
            return $true
        } catch {
            Write-Warn "Could not update $Kind task '$Name': $($_.Exception.Message)"
            return $false
        }
    }
    if (-not (Test-IndexStartAllowed -Name $Name)) { return $true }
    # Create a missing task (may be refused without admin on locked-down boxes).
    try {
        Register-ScheduledTask -TaskPath '\' -TaskName $Name -Action $Spec.Action -Trigger $Spec.Trigger -Settings $Spec.Settings -Principal $Spec.Principal -ErrorAction Stop | Out-Null
        Write-Ok "$Kind task registered: $Name"
        return $true
    } catch {
        if (-not (Test-AccessDenied $_)) { Write-Warn "Could not register $Kind task '$Name': $($_.Exception.Message)"; return $false }
        Write-Warn ("$Kind task '$Name' needs creation but this machine refuses scheduled-task creation without elevation. " +
            "Per policy the installer stays user-mode and does NOT elevate; any existing task keeps running. " +
            "To create/normalize it: run  agent-index-install register-tasks -AllowTaskElevation  (elevates ONLY the task step).")
        return $false
    }
}

function Invoke-ScopedElevation {
    # Re-run THIS installer elevated for a task-ONLY action (never install/update).
    param([string]$ElevAction)
    $childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath, $ElevAction, '-AllowTaskElevation')
    if ($InstallDir) { $childArgs += @('-InstallDir', $InstallDir) }
    if ($env:AGENT_INDEX_INSTALLATION_CONFIG) {
        $childArgs += @('-InstallationConfig', $env:AGENT_INDEX_INSTALLATION_CONFIG)
    }
    $quotedArgs = ($childArgs | ForEach-Object {
        '"' + [regex]::Replace([regex]::Replace($_, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
    }) -join ' '
    try {
        Write-Host '  ...    Requesting elevation for the task-scheduling step ONLY (UAC)...'
        $p = Start-Process pwsh -Verb RunAs -ArgumentList $quotedArgs -PassThru -Wait -ErrorAction Stop
        if ($p.ExitCode -eq 0) { Write-Ok 'Task-scheduling step completed (elevated).'; return $true }
        Write-Warn "Elevated task-scheduling step exited with code $($p.ExitCode)."
        return $false
    } catch {
        Write-Warn "Elevation for the task-scheduling step was cancelled or failed: $($_.Exception.Message)"
        return $false
    }
}

function Invoke-RegisterTasks {
    # The ONLY task-scheduling entry point that may elevate -- and it elevates
    # ONLY itself (task registration), never a full install/update. This is an
    # explicit per-machine upgrade from on-demand user mode to Windows
    # Scheduled Tasks for boxes that want logon activation / restart policy /
    # missed-trigger recovery. Opt-in via -AllowTaskElevation /
    # AGENT_INDEX_ALLOW_TASK_ELEVATION=1.
    if ($NoService) { Write-Skip 'Task scheduling skipped (-NoService)'; return }
    if ((Test-TaskElevationOptIn) -and -not (Test-Elevated)) {
        if (-not (Invoke-ScopedElevation -ElevAction 'register-tasks')) {
            throw 'Task-scheduling elevation did not complete; tasks were not registered'
        }
        return
    }
    Invoke-IndexTaskScheduling
}

function Write-ServiceFiles {
    if (-not (Test-Path $EnvFile)) {
        [System.IO.File]::WriteAllText($EnvFile, "# agent-index service environment`nAGENT_INDEX_HOST=127.0.0.1`n# AGENT_INDEX_PORT=0  # unset/0 = OS-assigned dynamic port advertised via rendezvous`n", $utf8NoBom)
        Write-Ok "Service env: $EnvFile"
    } else { Write-Skip "Service env already exists: $EnvFile" }
    $uv = Publish-IndexServiceSupport -Root $InstallDir
    $launcherContent = @"
`$ErrorActionPreference = 'Stop'
`$env:PYTHONUTF8 = '1'
. '$((Join-Path $InstallDir 'bin\service-runtime.ps1') -replace "'","''")' ``
    -Root '$($InstallDir -replace "'","''")' -Uv '$($uv -replace "'","''")'
`$env:AGENT_INDEX_HOME = `$IndexServiceRoot
`$envFile = Join-Path `$IndexServiceRoot 'service.env'
if (Test-Path `$envFile) {
    Get-Content `$envFile | ForEach-Object {
        `$line = `$_.Trim()
        if (`$line -and -not `$line.StartsWith('#') -and `$line.Contains('=')) {
            `$k, `$v = `$line.Split('=', 2)
            [Environment]::SetEnvironmentVariable(`$k.Trim(), `$v.Trim(), 'Process')
        }
    }
}
& `$IndexServicePython -I -B -X utf8 -m agent_index start
exit `$LASTEXITCODE
"@
    [System.IO.File]::WriteAllText($Launcher, $launcherContent, [Text.UTF8Encoding]::new($true))
}

# ── DEFAULT lifecycle: user-mode auto-run (NO scheduled task, NO elevation) ────
# The default way the daemon runs is a plain user-mode process, started/kept
# alive by the user-mode CLI and explicit `ensure` action. Scheduled
# tasks are an OPT-IN advanced tier (`register-tasks`) -- never the default, and
# never in the start/stop path. See docs/install-contract.md § Hard rules.
function Get-ActiveServicePort {
    $aj = Join-Path $InstallDir 'active.json'
    if (-not (Test-Path $aj)) { return $null }
    try { return [int]((Get-Content $aj -Raw | ConvertFrom-Json).active.port) } catch { return $null }
}

function Get-IndexManagementPython {
    param([Parameter(Mandatory)][string]$Python, [ref]$SelectedUv)
    $uv = if ($WheelProfile) { $WheelUv } else {
        $command = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($command) { $command.Source } else { Join-Path $InstallDir 'tool\uv.exe' }
    }
    . (Join-Path (Split-Path -Parent $script:InstallerDependencyPolicy) 'bootstrap-uv.ps1')
    $selection = Resolve-UvRuntimePython -ExpectedPython $Python -UvPath $uv -InvokeCaptured {
        param($FilePath, $ArgList, $Environment)
        $nativeError = ''
        $output = Invoke-Hidden -FilePath $FilePath -ArgList $ArgList `
            -Environment $Environment -ErrorOutput ([ref]$nativeError) `
            -CaptureEncoding ([Text.UTF8Encoding]::new($false))
        return [pscustomobject]@{
            ExitCode = $LASTEXITCODE; Stdout = [string]$output; Stderr = $nativeError
        }
    }
    if ($selection.Status -cne 'selected') {
        throw 'Index management requires prepared UV prerequisites; use explicit installation management.'
    }
    if ($SelectedUv) { $SelectedUv.Value = $selection.Uv }
    return $selection.Python
}

function Get-ActiveSlotPython {
    param([ref]$SelectedUv)
    # Older management snapshots must address the completed active generation.
    $previousRoot = $env:AGENT_RT_ROOT
    try {
        $env:AGENT_RT_ROOT = $InstallDir
        . (Join-Path $PSScriptRoot 'resolve-runtime.ps1') -TraceMode read-only
        $python = $AgentRtPy
    } finally { $env:AGENT_RT_ROOT = $previousRoot }
    if ($python) {
        if ($SelectedUv) {
            return (Get-IndexManagementPython -Python $python -SelectedUv $SelectedUv)
        }
        return (Get-IndexManagementPython -Python $python)
    }
    return $null
}

function Test-ServiceHealthy {
    param([string]$ExpectedVersion = '')
    if ($ExpectedVersion) {
        $probe = @'
import re, sys
from agent_index.__main__ import _owned_service_status, _routing_endpoint
endpoint = _routing_endpoint()
if endpoint is None or type(endpoint.pid) is not int or endpoint.pid <= 0:
    raise SystemExit(1)
actual, expected = endpoint.version, sys.argv[1]
if not any(marker in value for marker in ('+source.', '.source.') for value in (actual, expected)):
    actual, expected = (re.sub(r'-dev(\d+)$', r'.dev\1', value) for value in (actual, expected))
if actual != expected:
    raise SystemExit(1)
health = _owned_service_status(
    endpoint.base_url, expected_version=endpoint.version, expected_pid=endpoint.pid, timeout=3.0,
)
raise SystemExit(0 if health.get('status') == 'ok' else 1)
'@
        $healthPython = Get-IndexManagementPython -Python $LinkPython
        $result = Invoke-NativeCapture { & $healthPython -I -B -X utf8 -c $probe $ExpectedVersion }
        if ($result.ExitCode -ne 0 -and $result.Output) { Write-Warn $result.Output }
        return ($result.ExitCode -eq 0)
    }
    # Health-gate on the LIVE routing endpoint (active.json), not a static port:
    # a stale active.json pointing at a dead pid correctly reads as unhealthy.
    $port = Get-ActiveServicePort
    if (-not $port) { return $false }
    try {
        $r = Invoke-WebRequest "http://127.0.0.1:$port/health" -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Ensure-ServiceRunning {
    # Idempotent, user-mode, no-elevation. If a healthy daemon already serves the
    # routing endpoint, do nothing; otherwise start one via the ZDD cutover
    # primitive (`agent-index deploy`), which spawns a DETACHED user-mode daemon
    # and flips routing -- robust to a stale/dead active.json. Never a task.
    if ($NoService) { Write-Skip 'Service ensure skipped (-NoService)'; return }
    if (-not (Test-IndexStartAllowed -Name $TaskName -Refresh)) { Write-Skip 'Service start is held'; return }
    # A client runs NO local indexer daemon: its MCP/CLI reach the designated
    # host's service over the trusted SSH transport (config.client_url ->
    # configured endpoint). Only a host runs a local service. This mirrors the
    # engine gate in Ensure-Running and the single-host-service architecture
    # (docs/architecture.md: a fleet fans in SSH forwards to ONE host service,
    # never a fleet of listeners).
    $role = Get-ActivationRole
    if ($role -ne 'host') {
        Write-Skip "Local indexer service skipped (role: $role) -- only an explicitly configured host runs a local daemon"
        return
    }
    # Deploy the ACTIVE (current-version marker) slot -- NOT $LinkPython (this
    # install.ps1's own build): explicit `ensure` from an older installed
    # snapshot must keep the active version serving, never drag it back (#1504).
    $activePy = Get-ActiveSlotPython
    if (-not (Test-Path $activePy)) { Write-Skip 'Runtime not installed -- service not ensured'; return }
    Write-ServiceFiles
    if (Test-ServiceHealthy) { Write-Skip 'Service already healthy (user-mode daemon serving)'; return }
    # The body runs in its own scope: 'Continue' there keeps Windows PowerShell
    # 5.1 from turning the command's stderr (progress, warnings) into a
    # terminating error under this script's 'Stop', and ends with the body.
    $code = Invoke-WithEnvFile -Path $EnvFile -Body {
        if (-not (Test-IndexStartAllowed -Name $TaskName -Refresh)) { Write-Skip 'Service start is held'; return 'held' }
        $ErrorActionPreference = 'Continue'
        & $activePy -I -B -X utf8 -m agent_index deploy 2>&1 | Out-Host
        $LASTEXITCODE
    }
    if ($code -eq 'held') { return }
    if (Test-ServiceHealthy) { Write-Ok 'Service ensured (user-mode daemon)' }
    else { Write-Warn "Service ensure attempted (deploy exit $code) -- endpoint not yet healthy (it may still be starting)" }
}

function Ensure-EngineRunning {
    param([switch]$RequireReady)
    # Host-side durable embedding engine, user-mode (NO scheduled task). Left warm
    # if already serving; else started detached from the durable venv.
    if ($NoService) { Write-Skip 'Engine ensure skipped (-NoService)'; return }
    if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine start is held'; return }
    if ((Get-RequiredRuntimeRole) -ne 'host') { Write-Skip 'Engine ensure skipped (not a configured host)'; return }
    if (-not (Test-Path $EngineVenvPython)) { Write-Skip 'Engine runtime not provisioned -- engine not ensured'; return }
    # Manage the engine from the active (updated) index runtime: the durable
    # engine runtime is preserved across updates, so its own CLI may predate
    # options this installer relies on. The management code still launches the
    # engine with the preserved engine interpreter (resolved from the home).
    $managementUv = $null
    $managePy = Get-ActiveSlotPython -SelectedUv ([ref]$managementUv)
    if (-not (Test-Path $managePy)) { Write-Warn 'Index runtime not installed -- the engine is not started'; return }
    Write-EngineFiles
    # As in Ensure-ServiceRunning, 'Continue' is scoped to the body.
    $code = Invoke-WithEnvFile -Path $EngineEnvFile -Extra @{
        AGENT_INDEX_ENGINE_HOME = $EngineHome; AGENT_INDEX_UV = $managementUv
    } -Body {
        if (-not (Test-IndexStartAllowed -Name $EngineTaskName -Refresh)) { Write-Skip 'Engine start is held'; return 'held' }
        if (-not $RequireReady -and (Test-EnginePort)) { return 'serving' }
        # Admission, not a stale env-file binding, owns this child's UV.
        $env:AGENT_INDEX_UV = $managementUv
        $ErrorActionPreference = 'Continue'
        & $managePy -I -B -X utf8 -m agent_index engine start --strict 2>&1 | Out-Host
        $LASTEXITCODE
    }
    if ($code -eq 'held') { return }
    if ($code -eq 'serving') { Write-Skip 'Engine already serving -- leaving the warm engine untouched' }
    elseif ($code -eq 0) { Write-Ok 'Engine ensured (user-mode durable daemon)' }
    elseif ($RequireReady) { throw "Engine start exited $code -- the required durable engine is not serving" }
    else { Write-Warn "Engine start exited $code -- the durable engine is not serving" }
}

function Ensure-Running {
    # The DEFAULT user-mode lifecycle. No task, no elevation. Called by
    # install/update/start and explicit `ensure`. A host runs the engine
    # then the local service; a client runs neither (Ensure-ServiceRunning
    # self-gates on role), so this is a no-op on a client.
    if ((Get-ActivationRole) -eq 'host') { Ensure-EngineRunning }
    Ensure-ServiceRunning
}

function Invoke-ServiceCutover {
    # Installer-driven zdd cutover on UPDATE (Thread B; docs/patterns/graceful-daemon-cutover.md).
    # Ensure-ServiceRunning only deploys when the service is UNHEALTHY, so a routine
    # update of a HEALTHY service would leave the old build serving stale code. On
    # update, drive the cutover explicitly: if a live service is serving, `deploy`
    # (the internal zdd active/passive seam) stands the new slot up passive, flips
    # routing, drains, and retires the old -- so activation moves the service to the
    # new version with no operator step (invariant #1). No live service -> start one.
    if ($NoService) { Write-Skip 'Service cutover skipped (-NoService)'; return }
    if (-not (Test-IndexStartAllowed -Name $TaskName -Refresh)) { Write-Skip 'Service start is held'; return }
    if (-not (Test-IndexPublicationFresh -Version $SrcVersion -AllowDowngrade $Force)) {
        Write-Skip 'Newer runtime or stamp superseded service deployment'
        return
    }
    $role = Get-ActivationRole
    $maintainExistingHost = (
        $role -ne 'host' -and
        (Get-MachineRole) -eq 'host'
    )
    if ($role -ne 'host' -and -not $maintainExistingHost) {
        Write-Skip "Service cutover skipped (role: $role) -- only a repository or machine configured host is updated"
        return
    }
    if (-not (Test-Path $LinkPython)) { throw 'Required service runtime is unavailable; service was not updated' }
    $deployPython = Get-IndexManagementPython -Python $LinkPython
    Write-ServiceFiles
    Invoke-WithEnvFile -Path $EnvFile -Body {
        if (-not (Test-IndexStartAllowed -Name $TaskName -Refresh)) { Write-Skip 'Service start is held'; return }
        Write-Step 'Deploying the selected service runtime through its native owner...'
        $previousPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            & $deployPython -I -B -X utf8 -m agent_index deploy 2>&1 | Out-Host
            $deployExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousPreference
        }
        if ($deployExit -ne 0) { throw "Service deployment failed (exit $deployExit); a healthy predecessor is not update success" }
        if (-not (Test-ServiceHealthy -ExpectedVersion $SrcVersion)) {
            throw "Selected service runtime $SrcVersion is not serving with its expected ownership"
        }
        Write-Ok "Selected service runtime $SrcVersion is ready"
    }
}

function Publish-FileAtomically {
    [CmdletBinding(DefaultParameterSetName='Content')]
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory, ParameterSetName='Content')][string]$Content,
        [Parameter(Mandatory, ParameterSetName='Source')][string]$Source
    )
    $Path = [IO.Path]::GetFullPath($Path)
    $temporary = "$Path.tmp-$PID-$([Guid]::NewGuid().ToString('N'))"
    $backup = "$temporary.bak"
    try {
        if ($PSCmdlet.ParameterSetName -eq 'Source') {
            $invalid = [IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint
            if ([IO.File]::GetAttributes($Source) -band $invalid) {
                throw 'Runtime helper source must be an ordinary file'
            }
            [IO.File]::Copy($Source, $temporary, $false)
        } else {
            [IO.File]::WriteAllText($temporary, $Content, (New-Object Text.UTF8Encoding($false)))
        }
        for ($attempt = 1; $true; $attempt++) {
            try {
                if (Test-Path -LiteralPath $Path) { [IO.File]::Replace($temporary, $Path, $backup) }
                else { [IO.File]::Move($temporary, $Path) }
                return
            } catch {
                if ($attempt -ge 20) { throw }
                Start-Sleep -Milliseconds 100
            }
        }
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
        if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Force }
    }
}

function New-IndexMutex {
    param([string]$Name)
    return (New-Object Threading.Mutex($false, $Name) -ErrorAction Stop)
}

function Enter-IndexStampLock {
    param([string]$Scope, [int]$TimeoutSeconds = 20, [string]$LockRoot = $InstallDir, [switch]$RequireGlobal)
    $identity = [IO.Path]::GetFullPath($LockRoot).TrimEnd('/\')
    if ($env:OS -eq 'Windows_NT') { $identity = $identity.ToLowerInvariant() }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
    $stampHash = [BitConverter]::ToString(
        $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($identity))
    ).Replace('-', '').Substring(0, 24)
    } finally { $sha.Dispose() }
    $stampMutexName = if ($env:OS -eq 'Windows_NT') {
        "Global\CopilotExtensions.AgentIndex.Stamp.$stampHash.$Scope"
    } else {
        "CopilotExtensions.AgentIndex.Stamp.$stampHash.$Scope"
    }
    try {
        $stampMutex = New-IndexMutex -Name $stampMutexName
    } catch [System.UnauthorizedAccessException] {
        if ($env:OS -ne 'Windows_NT' -or $RequireGlobal) { throw }
        Write-Warn "Global $Scope mutex creation denied -- using Local; cross-session serialization is unavailable"
        $stampMutex = New-IndexMutex -Name $stampMutexName.Replace('Global\', 'Local\')
    }
    try {
        try { $held = $stampMutex.WaitOne([TimeSpan]::FromSeconds($TimeoutSeconds)) }
        catch [Threading.AbandonedMutexException] { $held = $true }
        if (-not $held) { throw "Timed out waiting for the agent-index $Scope lock." }
        return $stampMutex
    } catch { $stampMutex.Dispose(); throw }
}

function Enter-IndexBuildLock {
    param([string]$VenvPath, [ValidateRange(0, 180)][int]$TimeoutSeconds = 180)
    # Use the established 180-second build admission window, not the short stamp wait.
    return (Enter-IndexStampLock -Scope 'Build' -LockRoot $VenvPath -TimeoutSeconds $TimeoutSeconds)
}

function Get-IndexUv {
    if ($WheelProfile) { return (Get-Command $WheelUv -CommandType Application -ErrorAction Stop).Source }
    $mutex = Enter-IndexStampLock -Scope 'Uv' -LockRoot $InstallDir -TimeoutSeconds 180
    try {
        return (Ensure-Uv -InstallRoot $InstallDir)
    } finally {
        [void]$mutex.ReleaseMutex(); $mutex.Dispose()
    }
}

function Test-IndexSelectedWheel {
    # install-capability: index-selected-wheel-v1
    return $WheelProfile -and $NativeWheelSelection.runtime_version -and
        $env:AGENT_INDEX_ALLOW_DOWNGRADE -ceq "wheel:$($NativeWheelSelection.runtime_version)"
}

function Test-IndexPublicationFresh {
    param([Parameter(Mandatory)][string]$Version, [bool]$AllowDowngrade = $false)
    if ($AllowDowngrade -or $SelectedWheelReplacement) { return $true }
    foreach ($marker in @('current-version', 'stamped-version')) {
        $path = Join-Path $InstallDir $marker
        if ((Test-Path -LiteralPath $path) -and
            (Test-VersionLt -A $Version -B ([IO.File]::ReadAllText($path).Trim()))) {
            return $false
        }
    }
    return $true
}

function Publish-IndexRuntime {
    $mutex = Enter-IndexStampLock -Scope 'Publish'
    try {
        Assert-SourceRuntime
        $script:RuntimePublicationSuperseded = $false
        if (-not (Test-IndexPublicationFresh -Version $SrcVersion -AllowDowngrade $Force)) {
            $script:RuntimePublicationSuperseded = $true
            Write-Skip 'Newer runtime or stamp superseded runtime publication'
            return $false
        }
        if (-not (Invoke-VersionedActivate)) { return $false }
        Deploy-SetupGatedBinstub
        Write-Manifest
        return $true
    } finally {
        [void]$mutex.ReleaseMutex(); $mutex.Dispose()
    }
}

function Materialize-IndexSnapshot {
    param([string]$SnapshotDir)
    $utf8 = New-Object Text.UTF8Encoding($false)
    $libraries = [ordered]@{
        'agent-configuration-layers' = 'configuration-layers'
        'agent-zdd' = 'zdd'
        'agent-procutil' = 'agent-procutil'
        'agent-dropin-registry' = 'dropin-registry'
        'agent-single-instance-lease' = 'single-instance-lease'
        'agent-update-driver' = 'update-driver'
    }
    $project = Join-Path $SnapshotDir 'pyproject.toml'
    $text = [IO.File]::ReadAllText($project)
    foreach ($entry in $libraries.GetEnumerator()) {
        $destination = Join-Path $SnapshotDir "libs\$($entry.Value)"
        if (-not (Test-Path -LiteralPath (Join-Path $destination 'pyproject.toml'))) {
            $source = Resolve-VendoredLib -LibName $entry.Value
            if (-not $source) { throw "Required snapshot library unavailable: $($entry.Value)" }
            Copy-Item -LiteralPath $source -Destination $destination -Recurse -ErrorAction Stop
        }
        $old = '{0} = {{ path = "../../libs/{1}", editable = true }}' -f $entry.Key, $entry.Value
        $text = $text.Replace($old, ('{0} = {{ path = "libs/{1}" }}' -f $entry.Key, $entry.Value))
        $nested = Join-Path $destination 'pyproject.toml'
        [IO.File]::WriteAllText($nested, [IO.File]::ReadAllText($nested).Replace(', editable = true }', ' }'), $utf8)
    }
    [IO.File]::WriteAllText($project, $text, $utf8)
    foreach ($ext in @('ps1', 'sh')) {
        $source = Join-Path $PluginDir "scripts\installer-engine.$ext"
        if (-not (Test-Path -LiteralPath $source)) {
            $source = Join-Path $PluginDir "..\..\libs\installer-engine\installer-engine.$ext"
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path $SnapshotDir "scripts\installer-engine.$ext") -Force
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

function New-IndexSnapshot {
    if ($script:SourceRuntimeIdentity) { return (Publish-SourceSnapshot) }
    $mutex = Enter-IndexStampLock -Scope 'Snapshot'
    $temporary = Join-Path $InstallDir "snapshots\.stage-$PID-$([Guid]::NewGuid().ToString('N'))"
    try {
        New-Item -ItemType Directory -Path $temporary -Force | Out-Null
        $exclude = @('.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist', '.pytest_cache', '.mypy_cache', 'tests')
        Get-ChildItem -LiteralPath $PluginDir -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $temporary $_.Name) -Recurse -Force
        }
        Materialize-IndexSnapshot -SnapshotDir $temporary
        Get-ChildItem -LiteralPath $temporary -Directory -Recurse -Force |
            Where-Object { $exclude -contains $_.Name } |
            Sort-Object { $_.FullName.Length } -Descending |
            ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force }
        $hash = & { $PluginDir = $temporary; Get-PayloadHash }
        $snapshot = Join-Path $InstallDir "snapshots\$SrcVersion-$hash"
        if (Test-Path -LiteralPath $snapshot) {
            $existingHash = & { $PluginDir = $snapshot; Get-PayloadHash }
            if ($existingHash -cne $hash) { throw 'Existing content-addressed snapshot is corrupt' }
        } else { [IO.Directory]::Move($temporary, $snapshot) }
        Publish-FileAtomically -Path (Join-Path $InstallDir "stamp-candidate-$SrcVersion") -Content $snapshot
        return $snapshot
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Recurse -Force }
        [void]$mutex.ReleaseMutex(); $mutex.Dispose()
    }
}

function Invoke-Stamp {
    Write-Step 'agent-index stamp; runtime deferred to explicit setup'
    if (-not $SrcVersion) { Write-Fail 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    # Never nest snapshot and publication locks: runtime builds may publish too.
    $snapshot = New-IndexSnapshot
    $mutex = Enter-IndexStampLock -Scope 'Publish'
    try {
        Assert-SourceRuntime
        if (-not $script:SourceRuntimeIdentity) {
            $candidate = [IO.File]::ReadAllText((Join-Path $InstallDir "stamp-candidate-$SrcVersion"))
            if ($candidate -cne $snapshot) { Write-Skip 'Newer same-version snapshot superseded this stamp'; return }
        }
        foreach ($marker in @('stamped-version', 'current-version')) {
            $path = Join-Path $InstallDir $marker
            if ((Test-Path -LiteralPath $path) -and -not $Force -and
                (Test-VersionLt -A $SrcVersion -B ([IO.File]::ReadAllText($path).Trim()))) {
                Write-Skip "Newer $marker superseded this stamp"; return
            }
        }
        if ($script:SourceRuntimeIdentity) {
            Publish-SourceRedirects -Snapshot $snapshot -PayloadOrigin $probePayload
        } else {
            Publish-FileAtomically -Path (Join-Path $InstallDir 'payload-origin') -Content $probePayload
            Publish-FileAtomically -Path (Join-Path $InstallDir 'payload-dir') -Content $snapshot
            Publish-FileAtomically -Path (Join-Path $InstallDir 'stamped-version') -Content $SrcVersion
        }
        Deploy-SetupGatedBinstub -PayloadRoot $snapshot
        Write-Ok "Snapshot: $snapshot"
        Write-Ok 'Stamped: agent-index binstub on PATH; runtime provisions after explicit setup.'
    } finally {
        [void]$mutex.ReleaseMutex(); $mutex.Dispose()
    }
}

function Invoke-Status {
    & (Join-Path $PSScriptRoot 'runtime-gate.ps1') status
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

function Invoke-Start {
    # Default user-mode start (no scheduled task). If the operator opted into the
    # task tier the task auto-runs the daemon anyway; this still ensures it.
    if (-not (Test-Path $LinkPython)) { Write-Fail 'Runtime not installed'; exit 1 }
    Ensure-Running
}

function Invoke-Stop {
    $stopPython = Get-ActiveSlotPython
    if ($stopPython -and (Test-Path -LiteralPath $stopPython)) {
        $cacheArgs = @(Get-IndexPythonCacheArgs -Root $InstallDir -Python $stopPython)
        & $stopPython -I @cacheArgs -X utf8 -m agent_index stop | Out-Host
        # The durable engine daemon is a SEPARATE detached process from the
        # light service stopped above (daemon.py, launched by 'engine start' /
        # Ensure-Running via a plain detached Popen, not necessarily under
        # $EngineTaskName). Stop-ScheduledTask below only tears down a task-
        # tracked process tree -- it does not touch this one if it was ever
        # started directly, so a bare Stop-ScheduledTask leaves it running
        # indefinitely (the "kill the detached child, not just the task"
        # gotcha in service-lifecycle-supervision.md). `engine stop` uses the
        # daemon's own pid file and is idempotent -- a no-op when the engine
        # was never started.
        & $stopPython -I @cacheArgs -X utf8 -m agent_index engine stop | Out-Host
    }
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Write-Ok "Service task stopped: $TaskName"
    }
    if (Get-ScheduledTask -TaskName $EngineTaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $EngineTaskName -ErrorAction SilentlyContinue
        Write-Ok "Engine daemon task stopped: $EngineTaskName"
    }
}

function Invoke-Uninstall {
    Invoke-IndexFiniteUninstall -Root $InstallDir -Mode '--check'
    if (-not (Test-Path -LiteralPath $InstallDir)) { Write-Ok 'Index runtime already absent'; return }
    if ($DryRun) {
        Write-Host '(dry run -- nothing will be changed)' -ForegroundColor Yellow
        Write-Host '[dry-run] would stop agent-index'
        if (Get-ItemProperty -Path $RunKey -Name $TaskName -ErrorAction SilentlyContinue) {
            Write-Host "[dry-run] would remove logon auto-start (HKCU Run): $TaskName"
        }
        if (Get-ItemProperty -Path $RunKey -Name $EngineTaskName -ErrorAction SilentlyContinue) {
            Write-Host "[dry-run] would remove logon auto-start (HKCU Run): $EngineTaskName"
        }
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Write-Host "[dry-run] would remove scheduled task: $TaskName"
        }
        if (Get-ScheduledTask -TaskName $EngineTaskName -ErrorAction SilentlyContinue) {
            Write-Host "[dry-run] would stop + remove scheduled task: $EngineTaskName"
        }
        foreach ($stub in @('agent-index.ps1', 'agent-index.cmd')) {
            $p = Join-Path $LocalBin $stub
            if (Test-Path $p) { Write-Host "[dry-run] would remove binstub: $p" }
        }
        if ($Purge) {
            if (Test-Path $EngineHome) { Write-Host "[dry-run] would PURGE engine home: $EngineHome" }
            if (Test-Path $InstallDir) { Write-Host "[dry-run] would PURGE: $InstallDir" }
        } else {
            Write-Host '[dry-run] would remove owned runtime generations, snapshots, selectors and helpers; data kept'
        }
        Write-Host 'agent-index uninstall dry run complete -- nothing was changed' -ForegroundColor Yellow
        return
    }
    Invoke-Stop
    if ($env:OS -eq 'Windows_NT' -and $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1') {
        & $driverPython @driverArguments --remove-broker
        if ($LASTEXITCODE -ne 0) { throw 'Owned primary broker removal failed; runtimes preserved' }
    }
    Remove-LogonAutostart -Name $TaskName
    Remove-LogonAutostart -Name $EngineTaskName
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    }
    if (Get-ScheduledTask -TaskName $EngineTaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $EngineTaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $EngineTaskName -Confirm:$false -ErrorAction SilentlyContinue
    }
    Invoke-IndexFiniteUninstall -Root $InstallDir -Mode '--remove-runtime'
    if ($Purge) {
        if (Test-Path -LiteralPath $EngineHome) { Remove-InstallRuntimeContent -InstallRoot $EngineHome }
        Remove-InstallRuntimeContent -InstallRoot $InstallDir
    }
    Write-Ok 'agent-index uninstalled'
}

$transactionMutex = $null
try {
if ($Action -eq 'register-tasks' -and -not $NoService -and (Test-TaskElevationOptIn) -and -not (Test-Elevated)) {
    # The elevated child owns admission; its waiting parent must not hold the mutex.
    if (-not (Invoke-ScopedElevation -ElevAction 'register-tasks')) {
        throw 'Task-scheduling elevation did not complete'
    }
    return
}
if ($Action -ne 'status' -and
    -not ($Action -eq 'uninstall' -and ($DryRun -or -not (Test-Path -LiteralPath $InstallDir)))) {
    $transactionTimeout = 20
    if ($env:INDEX_TRANSACTION_LOCK_TIMEOUT_SECONDS) {
        if ($env:INDEX_TRANSACTION_LOCK_TIMEOUT_SECONDS -notmatch '^[0-9]{1,3}$' -or
            [int]$env:INDEX_TRANSACTION_LOCK_TIMEOUT_SECONDS -gt 180) {
            throw 'Invalid Index transaction timeout (expected 0-180 seconds)'
        }
        $transactionTimeout = [int]$env:INDEX_TRANSACTION_LOCK_TIMEOUT_SECONDS
    }
    $transactionMutex = Enter-IndexStampLock -Scope 'Transaction' -TimeoutSeconds $transactionTimeout
}
if ($Action -in @('install', 'update', 'provision', 'ensure', 'start', 'engine', 'engine-update', 'register-tasks', 'task-retire')) {
    Initialize-IndexSchedulingPolicy
    if ($Action -eq 'task-retire') {
        if ($ScheduledTaskNames) { Remove-IndexScheduledTasks -Names $ScheduledTaskNames }
        else { Remove-IndexScheduledTasks }
        return
    }
    if ($Action -eq 'register-tasks') { Invoke-RegisterTasks; return }
    if ($script:IndexTaskPolicy -eq 'absent') { Remove-IndexScheduledTasks }
}
$ScriptDir = $PSScriptRoot
. (Join-Path $PSScriptRoot 'source-runtime.ps1')
$PackageVersion = $SrcVersion
$script:SourceRuntimeIdentity = $null
$SelectedWheelReplacement = $false
if ($Action -in @('install', 'update', 'provision', 'stamp')) {
    Initialize-SourceRuntime
    if ($WheelProfile) {
        Initialize-NativeWheelRuntime -Python $WheelPython -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-index' -Root $InstallDir
        $SelectedWheelReplacement = Test-IndexSelectedWheel
    }
    Assert-SourceRuntime
}
if ($Action -notin @('uninstall', 'stamp', 'engine', 'engine-update') -and
    ((Test-Path (Join-Path $EngineHome 'current-version')) -or
     (Test-Path (Join-Path $EngineHome 'last-known-good')))) {
    $bootstrap = Get-BootstrapPython
    if (-not $bootstrap) { throw 'Engine selection requires a bootstrap interpreter' }
    $selected = & $bootstrap -I -B (Join-Path $PSScriptRoot 'versioned_runtime.py') --root $EngineHome resolve-python
    if ($LASTEXITCODE -ne 0 -or -not $selected) { throw 'No completed engine runtime is selectable' }
    $EngineVenvPython = "$selected".Trim()
    $EngineVenv = Split-Path (Split-Path $EngineVenvPython)
}

try {
if ($Action -in @('install', 'update', 'provision')) {
    . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
    Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
}
switch ($Action) {
    'install' {
        Install-Runtime
        Invoke-ServiceCutover
        Ensure-EngineRunning -RequireReady
        if ($script:IndexTaskPolicy -eq 'enabled' -and -not $NoService -and (Get-RequiredRuntimeRole) -eq 'host') {
            Invoke-IndexTaskScheduling
        }
        Write-Skip 'Durable engine runtime unchanged; use engine / engine-update for the heavy stack'
    }
    'update' {
        Invoke-DowngradeGuard
        Install-Runtime
        Invoke-ServiceCutover
        Ensure-EngineRunning -RequireReady
        if ($script:IndexTaskPolicy -eq 'enabled' -and -not $NoService -and (Get-RequiredRuntimeRole) -eq 'host') {
            Invoke-IndexTaskScheduling
        }
        Write-Skip 'Durable engine runtime unchanged; use engine / engine-update for the heavy stack'
    }
    'ensure' {
        # Explicit lifecycle action; never invoked by a sessionStart hook.
        $ps1Stub = Join-Path $LocalBin 'agent-index.ps1'
        if (-not (Test-Path -LiteralPath $ps1Stub -PathType Leaf)) {
            foreach ($dir in @($InstallDir, $LocalBin)) {
                if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
            }
            Deploy-SetupGatedBinstub
        }
        Ensure-Running
    }
    'engine' { if (-not (Install-Engine)) { throw 'Engine runtime installation failed' }; Ensure-EngineRunning }
    'engine-update' { if (-not (Install-Engine -Upgrade)) { throw 'Engine runtime update failed' }; Restart-EngineDaemon }
    'status' { Invoke-Status }
    'start' { Invoke-Start }
    'stop' { Invoke-Stop }
    'uninstall' { Invoke-Uninstall }
    'stamp' { Invoke-Stamp }
    'provision' {
        Install-Runtime
        Invoke-ServiceCutover
        Ensure-EngineRunning -RequireReady
        if ($script:IndexTaskPolicy -eq 'enabled' -and -not $NoService -and (Get-RequiredRuntimeRole) -eq 'host') {
            Invoke-IndexTaskScheduling
        }
        Write-Skip 'Durable engine runtime unchanged; use engine / engine-update for the heavy stack'
    }
}

} finally {
    if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') {
        Stop-RuntimeConstruction
    }
}
} finally {
    if ($transactionMutex) {
        [void]$transactionMutex.ReleaseMutex()
        $transactionMutex.Dispose()
    }
}
