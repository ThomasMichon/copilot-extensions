<#
.SYNOPSIS
    Bootstrap the agent-machines runtime. PS5+ compatible.

.DESCRIPTION
    Creates the shared runtime at ~/.agent-machines/ -- a venv with the
    agent_machines package installed (via uv pip install) -- and deploys the
    `agent-machines` binstub into ~/.local/bin.

    Run once per machine. Idempotent -- safe to re-run for repairs or upgrades.

.PARAMETER InstallDir
    Override the runtime install directory (default: ~/.agent-machines).

.PARAMETER Force
    Re-create the venv even if it already exists.
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'init', 'uninstall', 'stamp', 'stamp-binstub', 'provision', 'cell-provision', 'cell-repair', 'cell-uninstall', 'cell-attribute-legacy', 'cell-deactivate', 'cell-retire-legacy', 'slot-provision', 'slot-validate', 'slot-complete', 'slot-completion-validate', 'slot-cutover')]
    [string]$Action = 'install',
    [string]$InstallDir,
    [string]$Context,
    [string]$ExpectedMarketplaceId,
    [string]$DurableHome,
    [string]$OriginPayloadRoot,
    [string]$ExpectedNamespaceGeneration,
    [string]$ExpectedInstallGeneration,
    [string]$ExpectedActivationGeneration,
    [string]$ExpectedTombstoneActivationGeneration,
    [switch]$ExpectTombstoneAbsent,
    [string]$ExpectedCurrentVersion,
    [switch]$ExpectCurrentAbsent,
    [string]$ExpectedLastKnownGoodVersion,
    [switch]$ExpectLastKnownGoodAbsent,
    [string]$ExpectedPayloadRoot,
    [string]$ExpectedPayloadVersion,
    [string]$SnapshotId,
    [string]$RuntimeVersion,
    [string]$MaintenanceToken,
    [switch]$Force,
    [Parameter(DontShow)][switch]$CellWatchdogChild,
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
        $Action -notin @('install', 'init', 'provision') -or $Context) {
        throw 'Closed wheels require profile, directory, Python and UV for install, init or provision'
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
. (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')

if ($Action -in @('cell-repair', 'cell-uninstall', 'cell-attribute-legacy', 'cell-deactivate', 'cell-retire-legacy')) {
    $lifecycleArgs = @($Action)
    $names = @{
        Context = 'context'; DurableHome = 'durable-home'; ExpectedMarketplaceId = 'expected-marketplace-id'
        ExpectedNamespaceGeneration = 'expected-namespace-generation'; ExpectedInstallGeneration = 'expected-install-generation'
        ExpectedActivationGeneration = 'expected-activation-generation'; ExpectedTombstoneActivationGeneration = 'expected-tombstone-activation-generation'
        ExpectTombstoneAbsent = 'expect-tombstone-absent'
        ExpectedCurrentVersion = 'expected-current-version'; ExpectCurrentAbsent = 'expect-current-absent'
        ExpectedLastKnownGoodVersion = 'expected-last-known-good-version'; ExpectLastKnownGoodAbsent = 'expect-last-known-good-absent'
        ExpectedPayloadRoot = 'expected-payload-root'; ExpectedPayloadVersion = 'expected-payload-version'
        SnapshotId = 'snapshot-id'; RuntimeVersion = 'runtime-version'; MaintenanceToken = 'maintenance-token'
    }
    foreach ($key in $PSBoundParameters.Keys) {
        if ($key -eq 'Action') { continue }
        if (-not $names.ContainsKey($key)) { throw "Unsupported cell lifecycle parameter: $key" }
        $value = $PSBoundParameters[$key]
        if ($value -is [Management.Automation.SwitchParameter]) {
            if ($value.IsPresent) { $lifecycleArgs += "--$($names[$key])" }
        } else {
            $lifecycleArgs += @("--$($names[$key])", [string]$value)
        }
    }
    . (Join-Path $PSScriptRoot 'cell-lifecycle-bootstrap.ps1')
    $python = Get-CellLifecyclePython
    Set-Location -LiteralPath $env:USERPROFILE
    [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
    & $python -I -B (Join-Path $PSScriptRoot 'cell_lifecycle.py') @lifecycleArgs
    exit $LASTEXITCODE
}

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
$CellMode = $false

. (Join-Path $PSScriptRoot 'legacy-transaction.ps1')
if ($Action -in @('install', 'init', 'stamp', 'stamp-binstub', 'provision', 'uninstall')) {
    if (-not $InstallDir) { $InstallDir = Join-Path $env:USERPROFILE '.agent-machines' }
    $InstallDir = Resolve-LegacyTransactionRoot $InstallDir
    $PSBoundParameters['InstallDir'] = $InstallDir
} elseif ($InstallDir) {
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
    $PSBoundParameters['InstallDir'] = $InstallDir
}
if ($Action -eq 'uninstall') {
    foreach ($key in $PSBoundParameters.Keys) {
        if ($key -notin @('Action', 'InstallDir')) { throw "Unsupported legacy uninstall parameter: $key" }
    }
    & (Join-Path $PSScriptRoot 'legacy-uninstall.ps1') -InstallDir $InstallDir
    exit $LASTEXITCODE
}

$originalBootstrapPython = [Environment]::GetEnvironmentVariable('COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON', 'Process')
$originalInstallDeadline = [Environment]::GetEnvironmentVariable('AGENT_MACHINES_INSTALL_DEADLINE_SEC', 'Process')
try {
$bootstrapClock = [Diagnostics.Stopwatch]::StartNew()
$bootstrapDeadline = 480
$bootstrapDeadlineText = $env:AGENT_MACHINES_INSTALL_DEADLINE_SEC
if (-not $bootstrapDeadlineText) { $bootstrapDeadlineText = $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC }
if (-not $bootstrapDeadlineText) { $InstallerWatchdogDefaultApplied = $true }
$bootstrapDeadlineEnabled = $true
if ($bootstrapDeadlineText -and (
    -not [int]::TryParse($bootstrapDeadlineText, [ref]$bootstrapDeadline) -or $bootstrapDeadline -le 0
)) {
    if ($Action -eq 'cell-provision' -or $Action -like 'slot-*') {
        throw 'Cell installer deadline must be a positive number of seconds.'
    }
    $bootstrapDeadlineEnabled = -not [int]::TryParse($bootstrapDeadlineText, [ref]$bootstrapDeadline)
    $bootstrapDeadline = 480
}
. (Join-Path $PSScriptRoot 'installer-bootstrap.ps1')
$script:MachinesInstallerSelection = $null
if ($Action -eq 'cell-provision' -or $Action -like 'slot-*') {
    if ([string]::IsNullOrWhiteSpace($Context) -or [string]::IsNullOrWhiteSpace($ExpectedMarketplaceId)) {
        throw "$Action requires -Context and -ExpectedMarketplaceId"
    }
}
if ($WheelProfile) {
    $env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON = $WheelPython
} elseif ($Action -ne 'stamp-binstub') {
    $operation = if ($Action -in @('install', 'init', 'provision', 'cell-provision')) {
        'Prepare'
    } else { 'Inspect' }
    Initialize-MachinesBootstrap -Operation $operation -TimeoutMilliseconds (
        [int]([Math]::Min(480000, $bootstrapDeadline * 1000.0))
    )
    $env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON = $script:MachinesInstallerSelection.Python
}

# Refuse every legacy mutation before self-staging creates or removes files.
$probePayload = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
    [IO.Path]::GetFullPath($env:COPILOT_PLUGIN_STAGED_FROM)
} else {
    (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
}
$probeHost = (Get-Process -Id $PID).Path
if ($Action -notin @(
    'cell-provision',
    'slot-provision',
    'slot-validate',
    'slot-complete',
    'slot-completion-validate',
    'slot-cutover'
)) {
    $probeLegacyRoot = if ($InstallDir) {
        [IO.Path]::GetFullPath($InstallDir)
    } else {
        Join-Path $env:USERPROFILE '.agent-machines'
    }
    $legacyProbe = Join-Path $PSScriptRoot 'installation-context\legacy-entrypoint-probe.ps1'
    if (-not (Test-Path -LiteralPath $legacyProbe -PathType Leaf)) {
        Write-Host '  [FAIL] Legacy mutation probe is unavailable' -ForegroundColor Red
        exit 1
    }
    & $probeHost -NoProfile -ExecutionPolicy Bypass -File $legacyProbe `
        -PayloadRoot $probePayload -LegacyRoot $probeLegacyRoot
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($bootstrapDeadlineEnabled) {
    $remaining = [Math]::Floor($bootstrapDeadline - $bootstrapClock.Elapsed.TotalSeconds)
    if ($remaining -le 0) { throw 'Installer deadline expired during bootstrap.' }
    $env:AGENT_MACHINES_INSTALL_DEADLINE_SEC = [string]$remaining
}

# The dependency-light cell-slot runner does not need the legacy installer's
# payload self-stage, whose staging root is itself legacy state.
$cellSlotAction = $Action -in @(
    'cell-provision',
    'slot-provision',
    'slot-validate',
    'slot-complete',
    'slot-completion-validate',
    'slot-cutover'
)
if ($cellSlotAction) {
    Set-Location -LiteralPath $env:USERPROFILE
    [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
    if (-not $CellWatchdogChild) {
        $deadline = 480
        $deadlineText = $env:AGENT_MACHINES_INSTALL_DEADLINE_SEC
        if (-not $deadlineText) { $deadlineText = $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC }
        if ($deadlineText -and (
            -not [int]::TryParse($deadlineText, [ref]$deadline) -or $deadline -le 0
        )) { throw 'Cell installer deadline must be a positive number of seconds.' }
        $forward = @()
        foreach ($key in $PSBoundParameters.Keys) {
            $value = $PSBoundParameters[$key]
            if ($value -is [Management.Automation.SwitchParameter]) {
                if ($value.IsPresent) { $forward += "-$key" }
            } else {
                $forward += @("-$key", [string]$value)
            }
        }
        $request = @{
            argv = @($probeHost, '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', $PSCommandPath, '-CellWatchdogChild') + $forward
            cwd = $env:USERPROFILE
            payload = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
            timeout = $deadline
        }
        & (Join-Path $PSScriptRoot 'installation-context/shell-caller-owned.ps1') `
            -Python $script:MachinesInstallerSelection.Python `
            -Worker (Join-Path $PSScriptRoot 'cell_installer.py') `
            -Request $request -TimeoutSeconds $deadline
        exit $LASTEXITCODE
    }
}

# Review finding (round 10): `stamp-binstub` (#3303, full-harness-startup-
# reliability) exists SPECIFICALLY so bootstrap-check.ps1's synchronous
# sessionStart-hook call stays sub-second, inside its 15s hook timeout. But
# the self-stage block right below unconditionally copies the WHOLE plugin
# payload (Copy-Item -Recurse, no excludes) before ANY action dispatches on
# a real marketplace install -- exactly the cost this two-stage split
# exists to avoid backgrounding, silently reintroducing the same
# command-not-found race on a slow disk/first invocation. Skip self-stage
# for this action alone, the same way cell-/slot- actions already do:
# Invoke-StampBinstubOnly only ever reads/writes via $probePayload/
# $InstallDir (never $PluginDir, since the round-7 fix), so it needs no
# staged copy to run correctly.
$skipLegacyStage = $cellSlotAction -or $Action -eq 'stamp-binstub'

# The common guard deliberately distrusts inherited stage markers.
if (-not $skipLegacyStage) {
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


# -- Output helpers (PS5-safe) ------------------------------------------

function Write-Ok      { param([string]$Msg) Write-Host "  [OK]   $Msg" -ForegroundColor Green }
function Write-Skip    { param([string]$Msg) Write-Host "  [SKIP] $Msg" -ForegroundColor Cyan }
function Write-Fail    { param([string]$Msg) Write-Host "  [FAIL] $Msg" -ForegroundColor Red }
function Write-Step    { param([string]$Msg) Write-Host "  ...    $Msg" -ForegroundColor DarkGray }
function Write-Warn    { param([string]$Msg) Write-Warning $Msg }

function Get-CellDeployManifest {
    param(
        [Parameter(Mandatory)][string]$ManifestPath,
        [Parameter(Mandatory)][string]$ContextPath,
        [Parameter(Mandatory)][string]$MarketplaceId
    )
    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
        if (
            (Test-Path -LiteralPath $ManifestPath) -or
            $null -ne (
                Get-Item -LiteralPath $ManifestPath -Force -ErrorAction SilentlyContinue
            )
        ) {
            throw 'Cell deploy manifest must be an ordinary file'
        }
        return $null
    }
    if (
        (Get-Item -LiteralPath $ManifestPath -Force).Attributes -band
        [IO.FileAttributes]::ReparsePoint
    ) {
        throw 'Cell deploy manifest must be an ordinary file'
    }
    try {
        $manifest = Get-Content -LiteralPath $ManifestPath -Raw |
            ConvertFrom-Json
    } catch {
        throw 'Cell deploy manifest is malformed'
    }
    if (
        (
            $manifest.schema_version -isnot [int] -and
            $manifest.schema_version -isnot [long]
        ) -or
        [long]$manifest.schema_version -ne 4 -or
        [string]$manifest.service -cne 'agent-machines' -or
        [string]$manifest.installation.marketplaceId -cne $MarketplaceId -or
        [string]$manifest.installation.pluginId -cne 'agent-machines' -or
        [string]$manifest.installation.context -cne ($ContextPath -replace '\\', '/') -or
        [string]$manifest.source.repo -cne 'copilot-extensions' -or
        [string]$manifest.source.plugin -cne 'agent-machines' -or
        [string]::IsNullOrWhiteSpace([string]$manifest.source.kind) -or
        [string]::IsNullOrWhiteSpace([string]$manifest.source.path) -or
        [string]::IsNullOrWhiteSpace([string]$manifest.source.version) -or
        (
            $null -ne $manifest.source.commit -and
            $manifest.source.commit -isnot [string]
        ) -or
        (
            $null -ne $manifest.source.branch -and
            $manifest.source.branch -isnot [string]
        ) -or
        $manifest.source.dirty -isnot [bool] -or
        [string]$manifest.runtime.kind -cne 'python' -or
        [string]::IsNullOrWhiteSpace([string]$manifest.runtime.version) -or
        [string]::IsNullOrWhiteSpace([string]$manifest.runtime.path) -or
        [string]::IsNullOrWhiteSpace([string]$manifest.runtime.interpreter) -or
        [string]::IsNullOrWhiteSpace([string]$manifest.runtime.selectedBy.kind) -or
        [string]::IsNullOrWhiteSpace([string]$manifest.runtime.selectedBy.path) -or
        [string]$manifest.runtime.selectedBy.version -cne
            [string]$manifest.runtime.version
    ) {
        throw 'Cell deploy manifest identity or source provenance is invalid'
    }
    $pluginRoot = Split-Path -Parent $ManifestPath
    $expectedRuntime = Join-Path (
        Join-Path $pluginRoot 'versions'
    ) ([string]$manifest.runtime.version)
    $expectedInterpreter = if ($env:OS -eq 'Windows_NT') {
        Join-Path $expectedRuntime 'Scripts\python.exe'
    } else {
        Join-Path $expectedRuntime 'bin/python'
    }
    $pathComparer = if ($env:OS -eq 'Windows_NT') {
        [StringComparer]::OrdinalIgnoreCase
    } else {
        [StringComparer]::Ordinal
    }
    try {
        $runtimePathValue = [string]$manifest.runtime.path
        $runtimeInterpreterValue = [string]$manifest.runtime.interpreter
        if ($env:OS -eq 'Windows_NT') {
            $runtimePathValue = $runtimePathValue -replace '/', '\'
            $runtimeInterpreterValue = $runtimeInterpreterValue -replace '/', '\'
        }
        $runtimePath = [IO.Path]::GetFullPath(
            $runtimePathValue
        )
        $runtimeInterpreter = [IO.Path]::GetFullPath(
            $runtimeInterpreterValue
        )
    } catch {
        throw 'Cell deploy manifest runtime paths are invalid'
    }
    if (
        -not $pathComparer.Equals(
            $runtimePath,
            [IO.Path]::GetFullPath($expectedRuntime)
        ) -or
        -not $pathComparer.Equals(
            $runtimeInterpreter,
            [IO.Path]::GetFullPath($expectedInterpreter)
        )
    ) {
        throw 'Cell deploy manifest runtime selection escapes its installation'
    }
    return $manifest
}

function Write-CellDeployManifest {
    param(
        [Parameter(Mandatory)][string]$PluginRoot,
        [Parameter(Mandatory)][string]$SourcePluginDir,
        [Parameter(Mandatory)][string]$SourceVersion,
        [Parameter(Mandatory)][string]$RuntimeSlot,
        [Parameter(Mandatory)][string]$RuntimeVersion,
        [Parameter(Mandatory)][string]$ContextPath,
        [Parameter(Mandatory)][string]$MarketplaceId,
        [switch]$PreserveSource
    )
    $selectedSourcePath = $SourcePluginDir
    $selectedSourceVersion = $RuntimeVersion
    $sourcePath = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
        $env:COPILOT_PLUGIN_STAGED_FROM
    } else {
        $SourcePluginDir
    }
    $kind = if (($sourcePath -replace '\\', '/') -match '/\.copilot/installed-plugins/') {
        'marketplace'
    } else {
        'local'
    }
    $commit = $null
    $branch = $null
    $dirty = $false
    $manifestPath = Join-Path $PluginRoot 'deploy-manifest.json'
    $existing = if ($PreserveSource) {
        Get-CellDeployManifest `
            -ManifestPath $manifestPath `
            -ContextPath $ContextPath `
            -MarketplaceId $MarketplaceId
    } else {
        $null
    }
    if ($null -ne $existing) {
        $kind = [string]$existing.source.kind
        $SourcePluginDir = [string]$existing.source.path
        $SourceVersion = [string]$existing.source.version
        $commit = $existing.source.commit
        $branch = $existing.source.branch
        $dirty = [bool]$existing.source.dirty
    }
    elseif ($kind -eq 'local' -and $SourceRuntimeIdentity) {
        $commit = $script:SourceManifestGit.commit
        $branch = $script:SourceManifestGit.branch
        $dirty = $script:SourceManifestGit.dirty
    }
    elseif ($kind -eq 'local') {
        $repoRoot = Split-Path -Parent (Split-Path -Parent $SourcePluginDir)
        try {
            $commit = git -C $repoRoot rev-parse --short HEAD 2>$null
            $branch = git -C $repoRoot rev-parse --abbrev-ref HEAD 2>$null
            $dirty = [bool](git -C $repoRoot status --porcelain 2>$null)
        } catch {
            $commit = 'unknown'
            $branch = 'unknown'
            $dirty = $false
        }
    }
    $runtimeInterpreter = if ($env:OS -eq 'Windows_NT') {
        (Join-Path $RuntimeSlot 'Scripts\python.exe') -replace '\\', '/'
    } else {
        (Join-Path $RuntimeSlot 'bin/python') -replace '\\', '/'
    }
    $selectedKind = if (
        ($selectedSourcePath -replace '\\', '/') -match
        '/\.copilot/installed-plugins/'
    ) {
        'marketplace'
    } else {
        'local'
    }
    $manifest = [ordered]@{
        schema_version = 4
        service = 'agent-machines'
        deployed_at = (Get-Date -Format 'o')
        deployed_by = "$([Environment]::MachineName.ToLowerInvariant())-$(
            if ($env:OS -eq 'Windows_NT') { 'windows' } else { 'posix' }
        )"
        source = [ordered]@{
            kind = $kind
            path = ($SourcePluginDir -replace '\\', '/')
            repo = 'copilot-extensions'
            plugin = 'agent-machines'
            version = $SourceVersion
            commit = $commit
            branch = $branch
            dirty = $dirty
        }
        runtime = [ordered]@{
            kind = 'python'
            version = $RuntimeVersion
            path = ($RuntimeSlot -replace '\\', '/')
            interpreter = $runtimeInterpreter
            selectedBy = [ordered]@{
                kind = $selectedKind
                path = ($selectedSourcePath -replace '\\', '/')
                version = $selectedSourceVersion
            }
        }
        installation = [ordered]@{
            marketplaceId = $MarketplaceId
            pluginId = 'agent-machines'
            context = ($ContextPath -replace '\\', '/')
        }
    }
    $tmp = "$manifestPath.tmp.$PID"
    if (-not $SourceRuntimeIdentity) { Assert-SourceRuntimeIdentity }
    if ($SourceRuntimeIdentity) {
        ($SourceRuntimeIdentity | ConvertFrom-Json).PSObject.Properties | ForEach-Object {
            $manifest[$_.Name] = $_.Value
        }
    }
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [IO.File]::WriteAllText(
        $tmp,
        (($manifest | ConvertTo-Json -Depth 6) + [Environment]::NewLine),
        $utf8
    )
    if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
        $backup = "$manifestPath.backup.$PID"
        [IO.File]::Replace($tmp, $manifestPath, $backup)
        Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
    } else {
        [IO.File]::Move($tmp, $manifestPath)
    }
}

function Get-CellSnapshotOwnerText {
    return (
        @(
            'copilot-extensions.agent-machines.snapshot-publish:v1'
            "marketplaceId=$ExpectedMarketplaceId"
            'pluginId=agent-machines'
            "snapshotId=$SrcVersion"
        ) -join "`n"
    ) + "`n"
}

function Test-OwnedCellSnapshot {
    param([Parameter(Mandatory)][string]$Root)
    $marker = Join-Path $Root '.agent-machines-snapshot-publish-owner'
    if (
        -not (Test-Path -LiteralPath $Root -PathType Container) -or
        ((Get-Item -LiteralPath $Root -Force).Attributes -band
            [IO.FileAttributes]::ReparsePoint) -or
        -not (Test-Path -LiteralPath $marker -PathType Leaf) -or
        ((Get-Item -LiteralPath $marker -Force).Attributes -band
            [IO.FileAttributes]::ReparsePoint)
    ) {
        return $false
    }
    $actual = [IO.File]::ReadAllText($marker).Replace("`r`n", "`n").TrimEnd("`n")
    $expected = (Get-CellSnapshotOwnerText).Replace("`r`n", "`n").TrimEnd("`n")
    return $actual -ceq $expected
}

function Remove-OwnedCellSnapshot {
    param([Parameter(Mandatory)][string]$Root)
    if (-not (Test-OwnedCellSnapshot -Root $Root)) { return $false }
    Remove-Item -LiteralPath $Root -Recurse -Force -ErrorAction Stop
    return $true
}

function Ensure-CellSnapshot {
    param([Parameter(Mandatory)][string]$SnapshotRoot)
    Assert-SourceRuntimeIdentity
    $ownerMarkerName = '.agent-machines-snapshot-publish-owner'
    $ownerMarker = Join-Path $SnapshotRoot $ownerMarkerName
    $provenance = Join-Path $SnapshotRoot 'snapshot-provenance.json'
    if (
        (Test-Path -LiteralPath $SnapshotRoot) -or
        $null -ne (Get-Item -LiteralPath $SnapshotRoot -Force -ErrorAction SilentlyContinue)
    ) {
        if (
            -not (Test-Path -LiteralPath $provenance) -and
            $null -eq (Get-Item -LiteralPath $provenance -Force -ErrorAction SilentlyContinue) -and
            (Test-OwnedCellSnapshot -Root $SnapshotRoot)
        ) {
            if (-not (Remove-OwnedCellSnapshot -Root $SnapshotRoot)) {
                throw 'Cannot recover the owned incomplete cell snapshot'
            }
        } else {
            & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
                snapshot-validate `
                -Context $Context `
                -ExpectedMarketplaceId $ExpectedMarketplaceId `
                -ExpectedPluginId agent-machines `
                -SnapshotId $SrcVersion `
                -DurableHome $DurableHome | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw 'Existing cell snapshot provenance validation failed'
            }
            if (Test-OwnedCellSnapshot -Root $SnapshotRoot) {
                Remove-Item -LiteralPath $ownerMarker -Force -ErrorAction Stop
            }
            Assert-SourceRuntimeIdentity -Payload $SnapshotRoot
            Assert-SourceRuntimeIdentity
            return
        }
    }

    if (-not (Test-Path -LiteralPath $snapshotsRoot -PathType Container)) {
        New-Item -ItemType Directory -Path $snapshotsRoot -Force | Out-Null
    }
    $payloadOwnerMarker = Join-Path $PluginDir $ownerMarkerName
    if (
        (Test-Path -LiteralPath $payloadOwnerMarker) -or
        $null -ne (
            Get-Item -LiteralPath $payloadOwnerMarker -Force -ErrorAction SilentlyContinue
        )
    ) {
        throw 'Payload uses the reserved cell snapshot publication marker'
    }
    $stage = Join-Path $snapshotsRoot (
        ".agent-machines-snapshot-$SrcVersion-$PID-$([Guid]::NewGuid().ToString('N'))"
    )
    New-Item -ItemType Directory -Path $stage -ErrorAction Stop | Out-Null
    $stageMarker = Join-Path $stage $ownerMarkerName
    $utf8NoBomLocal = New-Object System.Text.UTF8Encoding $false
    [IO.File]::WriteAllText(
        $stageMarker,
        (Get-CellSnapshotOwnerText),
        $utf8NoBomLocal
    )
    try {
        Get-ChildItem -LiteralPath $PluginDir -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName `
                -Destination (Join-Path $stage $_.Name) `
                -Recurse -Force -ErrorAction Stop
        }
    } catch {
        [void](Remove-OwnedCellSnapshot -Root $stage)
        throw 'Cannot copy the payload into the cell snapshot staging directory'
    }
    try {
        Assert-CellPayloadIdentity -Payload $stage
        Assert-SourceRuntimeIdentity
    } catch {
        [void](Remove-OwnedCellSnapshot -Root $stage)
        throw
    }
    if (
        (Test-Path -LiteralPath $SnapshotRoot) -or
        $null -ne (Get-Item -LiteralPath $SnapshotRoot -Force -ErrorAction SilentlyContinue)
    ) {
        [void](Remove-OwnedCellSnapshot -Root $stage)
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
            snapshot-validate `
            -Context $Context `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -ExpectedPluginId agent-machines `
            -SnapshotId $SrcVersion `
            -DurableHome $DurableHome | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw 'Concurrent cell snapshot publication is invalid'
        }
        Assert-SourceRuntimeIdentity -Payload $SnapshotRoot
        Assert-SourceRuntimeIdentity
        return
    }
    try {
        [IO.Directory]::Move($stage, $SnapshotRoot)
    } catch {
        if (Test-Path -LiteralPath $stage -PathType Container) {
            [void](Remove-OwnedCellSnapshot -Root $stage)
        }
        throw 'Cannot atomically publish the staged cell snapshot'
    }

    # Test-only interruption seam: production never sets this variable.
    if ($env:AGENT_MACHINES_CELL_SNAPSHOT_FAIL_BEFORE_STAMP) {
        [void](Remove-OwnedCellSnapshot -Root $SnapshotRoot)
        throw 'Injected failure before cell snapshot provenance publication'
    }
    & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
        snapshot-stamp `
        -Context $Context `
        -ExpectedMarketplaceId $ExpectedMarketplaceId `
        -ExpectedPluginId agent-machines `
        -ExpectedNamespaceGeneration $cellNamespaceGeneration `
        -ExpectedInstallGeneration $cellInstallGeneration `
        -SnapshotId $SrcVersion `
        -DurableHome $DurableHome | Out-Null
    if ($LASTEXITCODE -ne 0) {
        if (
            -not (Test-Path -LiteralPath $provenance) -and
            $null -eq (
                Get-Item -LiteralPath $provenance -Force -ErrorAction SilentlyContinue
            )
        ) {
            [void](Remove-OwnedCellSnapshot -Root $SnapshotRoot)
        }
        throw 'Cell snapshot provenance publication failed'
    }
    & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
        snapshot-validate `
        -Context $Context `
        -ExpectedMarketplaceId $ExpectedMarketplaceId `
        -ExpectedPluginId agent-machines `
        -SnapshotId $SrcVersion `
        -DurableHome $DurableHome | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'Published cell snapshot provenance validation failed'
    }
    if (-not (Test-OwnedCellSnapshot -Root $SnapshotRoot)) {
        throw 'Cell snapshot publication ownership marker changed'
    }
    Remove-Item -LiteralPath $ownerMarker -Force -ErrorAction Stop
    Assert-SourceRuntimeIdentity -Payload $SnapshotRoot
    Assert-SourceRuntimeIdentity
}

# -- Paths --------------------------------------------------------------

$PluginDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PkgSrcDir = Join-Path $PluginDir 'src\agent_machines'

if (-not $InstallDir) {
    $InstallDir = Join-Path $env:USERPROFILE '.agent-machines'
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
$legacyTransaction = $null
if (-not $cellSlotAction) {
    $InstallDir = Resolve-LegacyTransactionRoot $InstallDir
    $transactionArgs = @{ Root = $InstallDir }
    if ($Action -eq 'stamp-binstub') { $transactionArgs.MaximumWaitSec = 1 }
    $legacyTransaction = Enter-LegacyTransaction @transactionArgs
}
try {
$DefaultInstallDir = [IO.Path]::GetFullPath((Join-Path $env:USERPROFILE '.agent-machines'))
$VenvDir  = Join-Path $InstallDir '.venv'
$LocalBin = Join-Path $env:USERPROFILE '.local\bin'

if ($env:OS -eq 'Windows_NT') {
    $VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
} else {
    $VenvPython = Join-Path $VenvDir 'bin/python'
}

# === install-contract:v3 versioned-venv -- keep byte-identical across plugins ===
# Immutable per-version runtime (#581): build the venv into versions/<version>
# and publish the active one via the `<root>/current-version` plain-text marker.
# On Windows there is NO junction at all -- a reparse point was blocked by
# RedirectionGuard (WinError 448) on managed devices -- so the version-pinned
# binstub + deploy-manifest resolve the active slot straight from the marker. On
# POSIX a `.venv` symlink (not a reparse point) still publishes the active slot,
# but the marker is authoritative. A version bump builds a new slot beside the old
# one and republishes the marker (never mutates a live venv). The
# COPILOT_EXT_NO_VERSIONED opt-out is fully retired -- always versioned.
# scripts/versioned_runtime.py owns the marker publish + migration.
$LinkDir = $VenvDir                       # stable path the binstub/manifest reference
$LinkPython = $VenvPython
$VersionedRuntime = $true  # always versioned (junction-free marker model; COPILOT_EXT_NO_VERSIONED retired)
$SrcVersion = $null
$pyprojForVer = Join-Path $PluginDir 'pyproject.toml'
if (Test-Path $pyprojForVer) {
    $vl = Select-String -Path $pyprojForVer -Pattern '^\s*version\s*=' | Select-Object -First 1
    if ($vl) { $SrcVersion = ($vl.Line -replace '.*=\s*"([^"]+)".*', '$1') }
}
if ($SrcVersion) {
    $VenvDir = Join-Path (Join-Path $InstallDir 'versions') $SrcVersion
    if ($env:OS -eq 'Windows_NT') { $VenvPython = Join-Path $VenvDir 'Scripts\python.exe' }
    else { $VenvPython = Join-Path $VenvDir 'bin/python' }
    $LinkDir = $VenvDir
    $LinkPython = $VenvPython
} else {
    $VersionedRuntime = $false
}
# === end install-contract:v3 versioned-venv ===

function Get-MachinesBootstrapPython {
    if ($WheelProfile) { return $WheelPython }
    if (-not $script:MachinesInstallerSelection) { Initialize-MachinesBootstrap -Operation Inspect }
    return $script:MachinesInstallerSelection.Python
}

function Get-SourceRuntimeIdentity {
    param([string]$Payload = $PluginDir, [string]$ExpectedVersion = '')
    $py = Get-MachinesBootstrapPython
    $arguments = @('-I', '-B', (Join-Path $PSScriptRoot 'versioned_runtime_source.py'),
        '--payload', $Payload, '--package-version', $PackageVersion,
        '--plugin', 'agent-machines', '--format', 'json')
    if ($ExpectedVersion) { $arguments += @('--expected-runtime-version', $ExpectedVersion) }
    $nativeError = ''
    $detail = Invoke-Hidden -FilePath $py -ArgList $arguments -ErrorOutput ([ref]$nativeError) -StreamErrorOutput
    $code = $LASTEXITCODE
    if ($code -ne 0) { throw "Source runtime identity validation failed: $detail$nativeError" }
    return $detail.Trim()
}

function Initialize-SourceRuntime {
    $script:SourceRuntimeIdentity = $null
    try {
        [IO.File]::GetAttributes((Join-Path $PluginDir 'runtime-source.json')) | Out-Null
    } catch [IO.FileNotFoundException] {
        if (-not (Test-Path Env:\COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN)) { return }
    } catch [IO.DirectoryNotFoundException] {
        if (-not (Test-Path Env:\COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN)) { return }
    }
    $script:SourceRuntimeIdentity = Get-SourceRuntimeIdentity
    $script:SrcVersion = ($SourceRuntimeIdentity | ConvertFrom-Json).runtime_version
    $script:VenvDir = Join-Path (Join-Path $InstallDir 'versions') $SrcVersion
    $script:VenvPython = if ($env:OS -eq 'Windows_NT') {
        Join-Path $VenvDir 'Scripts\python.exe'
    } else { Join-Path $VenvDir 'bin/python' }
    $script:LinkDir = $VenvDir
    $script:LinkPython = $VenvPython
}

function Assert-SourceRuntimeIdentity {
    param([string]$Payload = $PluginDir)
    Assert-CellPayloadIdentity -Payload $Payload
    $metadataPresent = $true
    try {
        [IO.File]::GetAttributes((Join-Path $Payload 'runtime-source.json')) | Out-Null
    } catch [IO.FileNotFoundException] {
        $metadataPresent = $false
    } catch [IO.DirectoryNotFoundException] {
        $metadataPresent = $false
    }
    if ($SourceRuntimeIdentity -or $metadataPresent) {
        $identity = Get-SourceRuntimeIdentity -Payload $Payload -ExpectedVersion $SrcVersion
        if ($identity -cne $SourceRuntimeIdentity) {
            throw 'Source runtime identity changed after runtime selection; refusing publication'
        }
    }
}

function Assert-CellPayloadIdentity {
    param([string]$Payload = $PluginDir)
    if ($env:AGENT_MACHINES_EXPECTED_PAYLOAD_HASH) {
        $identity = Get-CellPayloadIdentity -Payload $Payload
        if ($identity -cne $env:AGENT_MACHINES_EXPECTED_PAYLOAD_HASH) {
            throw 'Payload content changed after selection; refusing publication'
        }
    }
}

function Get-CellPayloadIdentity {
    param([string]$Payload = $PluginDir)
    $python = Get-MachinesBootstrapPython
    $detail = Invoke-Hidden -FilePath $python -ArgList @(
        '-I', '-B', (Join-Path $PluginDir 'scripts/cell_installer.py'), 'identity',
        '--payload', $Payload, '--version', $PackageVersion
    )
    if ($LASTEXITCODE -ne 0) { throw 'Selected cell payload identity validation failed.' }
    return $detail.Trim()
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

function Initialize-MachinesInstallerIdentity {
    $script:PackageVersion = $SrcVersion
    Initialize-SourceRuntime
    if ($WheelProfile) {
        Initialize-NativeWheelRuntime -Python $WheelPython -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-machines' -Root $InstallDir
    }
    if ($cellSlotAction) {
        $script:SelectedPayloadHash = Get-CellPayloadIdentity
        if ($env:AGENT_MACHINES_EXPECTED_PAYLOAD_HASH -and
            $env:AGENT_MACHINES_EXPECTED_PAYLOAD_HASH -cne $SelectedPayloadHash) {
            throw 'Payload changed across the installation transaction'
        }
        $env:AGENT_MACHINES_EXPECTED_PAYLOAD_HASH = $SelectedPayloadHash
    }
    $selectedSourceIdentity = if ($SourceRuntimeIdentity) { $SourceRuntimeIdentity } else { '{}' }
    if ($env:AGENT_MACHINES_EXPECTED_SOURCE_IDENTITY -and
        $env:AGENT_MACHINES_EXPECTED_SOURCE_IDENTITY -cne $selectedSourceIdentity) {
        throw 'Source runtime identity changed across the installation transaction'
    }
    $env:AGENT_MACHINES_EXPECTED_SOURCE_IDENTITY = $selectedSourceIdentity
    if ($SourceRuntimeIdentity) {
        $sourceOwner = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
        $script:SourceManifestPath = $sourceOwner
        $script:SourceManifestGit = Get-GitInfo -Path (Split-Path -Parent (Split-Path -Parent $sourceOwner))
    }
}
Initialize-MachinesInstallerIdentity

if (
    $Action -in @('cell-provision', 'slot-cutover') -and
    -not $env:AGENT_MACHINES_CELL_PROVISION_LOCK_HELD
) {
    if ([string]::IsNullOrWhiteSpace($Context)) {
        Write-Fail "$Action requires -Context; ambient COPILOT_EXTENSIONS_CONTEXT is not authorization"
        exit 2
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedMarketplaceId)) {
        Write-Fail "$Action requires -ExpectedMarketplaceId"
        exit 2
    }
    $lockRunner = Join-Path $PSScriptRoot 'installation-context\installation-context.ps1'
    if (-not (Test-Path -LiteralPath $lockRunner -PathType Leaf)) {
        Write-Fail 'Installation-context runner is unavailable'
        exit 1
    }
    $lockDurableHome = $DurableHome
    if (-not $lockDurableHome) {
        $lockDurableHome = $Context
        1..5 | ForEach-Object {
            $lockDurableHome = Split-Path -Parent $lockDurableHome
        }
    }
    $lockValidatedJson = @(
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $lockRunner `
            validate `
            -Context $Context `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -ExpectedPluginId agent-machines `
            -DurableHome $lockDurableHome
    )
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "$Action context receipt validation failed before provisioning lock"
        exit 1
    }
    try {
        $lockValidated = ($lockValidatedJson -join "`n") | ConvertFrom-Json
    } catch {
        Write-Fail "$Action received malformed context validation before provisioning lock"
        exit 1
    }
    $lockPluginRoot = [string]$lockValidated.pluginRoot
    if (
        -not $lockPluginRoot -or
        -not (Test-Path -LiteralPath $lockPluginRoot -PathType Container)
    ) {
        Write-Fail "$Action context receipt did not resolve a plugin root"
        exit 1
    }
    $lockPath = Join-Path $lockPluginRoot '.payload-provision.lock'
    $lock = $null
    while (-not $lock) {
        try {
            $lock = [IO.File]::Open(
                $lockPath,
                [IO.FileMode]::OpenOrCreate,
                [IO.FileAccess]::ReadWrite,
                [IO.FileShare]::None
            )
        } catch {
            Start-Sleep -Milliseconds 200
        }
    }
    $lockForward = @()
    foreach ($key in $PSBoundParameters.Keys) {
        $value = $PSBoundParameters[$key]
        if ($value -is [Management.Automation.SwitchParameter]) {
            if ($value.IsPresent) { $lockForward += "-$key" }
        } else {
            $lockForward += "-$key"
            $lockForward += [string]$value
        }
    }
    $priorLockMarker = $env:AGENT_MACHINES_CELL_PROVISION_LOCK_HELD
    try {
        Assert-SourceRuntimeIdentity
        $env:AGENT_MACHINES_CELL_PROVISION_LOCK_HELD = '1'
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath @lockForward
        $lockedStatus = $LASTEXITCODE
    } finally {
        if ($null -eq $priorLockMarker) {
            Remove-Item Env:AGENT_MACHINES_CELL_PROVISION_LOCK_HELD -ErrorAction SilentlyContinue
        } else {
            $env:AGENT_MACHINES_CELL_PROVISION_LOCK_HELD = $priorLockMarker
        }
        $lock.Dispose()
    }
    exit $lockedStatus
}

# Test-only witness: the parent lock wrapper remains alive while this child
# represents the complete cell transaction. Concurrent tests assert that these
# start/end pairs never overlap. Production never sets this variable.
if (
    $Action -eq 'cell-provision' -and
    $env:AGENT_MACHINES_CELL_PROVISION_LOCK_SMOKE
) {
    Add-Content -LiteralPath $env:AGENT_MACHINES_CELL_PROVISION_LOCK_SMOKE `
        -Value "start $PID"
    $smokeDelay = 1000
    if ($env:AGENT_MACHINES_CELL_PROVISION_LOCK_SMOKE_MILLISECONDS) {
        [void][int]::TryParse(
            $env:AGENT_MACHINES_CELL_PROVISION_LOCK_SMOKE_MILLISECONDS,
            [ref]$smokeDelay
        )
    }
    Start-Sleep -Milliseconds ([Math]::Max(0, $smokeDelay))
    Add-Content -LiteralPath $env:AGENT_MACHINES_CELL_PROVISION_LOCK_SMOKE `
        -Value "end $PID"
    exit 0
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
        '-ExpectedPluginId', 'agent-machines',
        '-ExpectedPayloadRoot', $PluginDir,
        '-ExpectedPayloadVersion', $PackageVersion,
        '-SnapshotId', $SrcVersion,
        '-RuntimeVersion', $SrcVersion
    )
    if ($DurableHome) { $slotArgs += @('-DurableHome', $DurableHome) }
    Assert-SourceRuntimeIdentity
    & $probeHost @slotArgs
    exit $LASTEXITCODE
}

if ($Action -eq 'slot-cutover') {
    if ([string]::IsNullOrWhiteSpace($Context)) {
        Write-Fail 'slot-cutover requires -Context; ambient COPILOT_EXTENSIONS_CONTEXT is not authorization'
        exit 2
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedMarketplaceId)) {
        Write-Fail 'slot-cutover requires -ExpectedMarketplaceId'
        exit 2
    }
    if (
        [string]::IsNullOrWhiteSpace($ExpectedNamespaceGeneration) -or
        [string]::IsNullOrWhiteSpace($ExpectedInstallGeneration)
    ) {
        Write-Fail 'slot-cutover requires expected namespace and install generations'
        exit 2
    }
    if (-not $ExpectCurrentAbsent -and [string]::IsNullOrWhiteSpace($ExpectedCurrentVersion)) {
        Write-Fail 'slot-cutover requires -ExpectedCurrentVersion or -ExpectCurrentAbsent'
        exit 2
    }
    if ($ExpectCurrentAbsent -and -not [string]::IsNullOrWhiteSpace($ExpectedCurrentVersion)) {
        Write-Fail 'slot-cutover accepts only one current-version expectation'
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
        'slot-cutover',
        '-Context', $Context,
        '-ExpectedMarketplaceId', $ExpectedMarketplaceId,
        '-ExpectedPluginId', 'agent-machines',
        '-ExpectedPayloadRoot', $PluginDir,
        '-ExpectedPayloadVersion', $PackageVersion,
        '-SnapshotId', $SrcVersion,
        '-RuntimeVersion', $SrcVersion,
        '-ExpectedNamespaceGeneration', $ExpectedNamespaceGeneration,
        '-ExpectedInstallGeneration', $ExpectedInstallGeneration
    )
    if ($ExpectCurrentAbsent) {
        $slotArgs += '-ExpectCurrentAbsent'
    } else {
        $slotArgs += @('-ExpectedCurrentVersion', $ExpectedCurrentVersion)
    }
    if ($DurableHome) { $slotArgs += @('-DurableHome', $DurableHome) }
    $cutoverDurableHome = $DurableHome
    if (-not $cutoverDurableHome) {
        $cutoverDurableHome = $Context
        1..5 | ForEach-Object {
            $cutoverDurableHome = Split-Path -Parent $cutoverDurableHome
        }
    }
    $validatedJson = @(
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
            validate `
            -Context $Context `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -ExpectedPluginId agent-machines `
            -DurableHome $cutoverDurableHome
    )
    if ($LASTEXITCODE -ne 0) {
        Write-Fail 'slot-cutover could not validate manifest paths'
        exit 1
    }
    try {
        $validated = ($validatedJson -join "`n") | ConvertFrom-Json
    } catch {
        Write-Fail 'slot-cutover received malformed manifest paths'
        exit 1
    }
    if (-not $validated.pluginRoot -or -not $validated.versionsRoot) {
        Write-Fail 'slot-cutover could not resolve manifest paths'
        exit 1
    }
    try {
        $currentManifest = Get-CellDeployManifest `
            -ManifestPath (Join-Path ([string]$validated.pluginRoot) 'deploy-manifest.json') `
            -ContextPath $Context `
            -MarketplaceId $ExpectedMarketplaceId
        if ($ExpectCurrentAbsent) {
            if ($null -ne $currentManifest) {
                throw 'Cell deploy manifest exists while current runtime is expected absent'
            }
        } else {
            $manifestCurrentMarker = Join-Path (
                [string]$validated.pluginRoot
            ) 'current-version'
            if (
                $null -eq $currentManifest -or
                -not (Test-Path -LiteralPath $manifestCurrentMarker -PathType Leaf) -or
                ((Get-Item -LiteralPath $manifestCurrentMarker -Force).Attributes -band
                    [IO.FileAttributes]::ReparsePoint) -or
                ([IO.File]::ReadAllText($manifestCurrentMarker)).Trim() -cne
                    [string]$currentManifest.runtime.version
            ) {
                throw 'Cell deploy manifest does not match the current runtime selection'
            }
        }
    } catch {
        Write-Fail "Existing cell deploy manifest is invalid; refusing runtime cutover: $_"
        exit 1
    }
    Assert-SourceRuntimeIdentity
    $cutoverJson = @(& $probeHost @slotArgs)
    $cutoverStatus = $LASTEXITCODE
    if ($cutoverJson.Count -gt 0) {
        $cutoverJson | ForEach-Object { Write-Output $_ }
    }
    if ($cutoverStatus -ne 0) { exit $cutoverStatus }
    try {
        $cutover = ($cutoverJson -join "`n") | ConvertFrom-Json
    } catch {
        Write-Fail 'slot-cutover returned an invalid result'
        exit 1
    }
    if ([string]$cutover.status -ceq 'ready') {
        Write-CellDeployManifest `
            -PluginRoot ([string]$validated.pluginRoot) `
            -SourcePluginDir $PluginDir `
            -SourceVersion $PackageVersion `
            -RuntimeSlot (Join-Path ([string]$validated.versionsRoot) $SrcVersion) `
            -RuntimeVersion $SrcVersion `
            -ContextPath $Context `
            -MarketplaceId $ExpectedMarketplaceId `
            -PreserveSource
    }
    elseif ([string]$cutover.status -cne 'revalidation-required') {
        Write-Fail 'slot-cutover returned an invalid result'
        exit 1
    }
    exit 0
}

if ($Action -eq 'cell-provision') {
    if ([string]::IsNullOrWhiteSpace($Context)) {
        Write-Fail 'cell-provision requires -Context; ambient COPILOT_EXTENSIONS_CONTEXT is not authorization'
        exit 2
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedMarketplaceId)) {
        Write-Fail 'cell-provision requires -ExpectedMarketplaceId'
        exit 2
    }
    if (-not $OriginPayloadRoot) { $OriginPayloadRoot = $PluginDir }
    try {
        $OriginPayloadRoot = (Resolve-Path -LiteralPath $OriginPayloadRoot).Path
    } catch {
        Write-Fail 'cell-provision origin payload root is unavailable'
        exit 2
    }
    if (-not $DurableHome) {
        $DurableHome = $Context
        1..5 | ForEach-Object { $DurableHome = Split-Path -Parent $DurableHome }
    }
    $slotRunner = Join-Path $PSScriptRoot 'installation-context\installation-context.ps1'
    $statusJson = @(
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
            status `
            -Context $Context `
            -PayloadRoot $OriginPayloadRoot `
            -PluginId agent-machines `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -ExpectedPluginId agent-machines `
            -ExpectedPayloadRoot $OriginPayloadRoot `
            -DurableHome $DurableHome `
            -LegacyRoot (Join-Path $env:USERPROFILE '.agent-machines') # marketplace-isolation: allow legacy compatibility root
    )
    if ($LASTEXITCODE -ne 0) {
        Write-Fail 'cell-provision could not validate installation activation'
        exit 1
    }
    try { $status = ($statusJson -join "`n") | ConvertFrom-Json } catch {
        Write-Fail 'cell-provision received malformed installation status'
        exit 1
    }
    if (
        [string]$status.status -cne 'ready' -or
        [string]$status.reason -cne 'namespaced-active' -or
        [string]$status.actualMode -cne 'namespaced'
    ) {
        Write-Fail (
            'cell-provision requires an active validated namespaced installation ' +
            "(status=$($status.status) reason=$($status.reason))"
        )
        exit 3
    }
    $validatedJson = @(
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
            validate `
            -Context $Context `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -ExpectedPluginId agent-machines `
            -ExpectedPayloadRoot $OriginPayloadRoot `
            -DurableHome $DurableHome
    )
    if ($LASTEXITCODE -ne 0) {
        Write-Fail 'cell-provision context receipt validation failed'
        exit 1
    }
    try { $validated = ($validatedJson -join "`n") | ConvertFrom-Json } catch {
        Write-Fail 'cell-provision received malformed context validation'
        exit 1
    }
    $pluginRoot = [string]$validated.pluginRoot
    $snapshotsRoot = [string]$validated.snapshotsRoot
    $versionsRoot = [string]$validated.versionsRoot
    $cellNamespaceGeneration = [string]$validated.namespaceGeneration
    $cellInstallGeneration = [string]$validated.generation
    if (
        -not $pluginRoot -or
        -not $snapshotsRoot -or
        -not $versionsRoot -or
        -not $cellNamespaceGeneration -or
        -not $cellInstallGeneration
    ) {
        Write-Fail 'cell-provision context receipt is incomplete'
        exit 1
    }
    $InstallDir = $pluginRoot
    $currentMarker = Join-Path (Split-Path -Parent $versionsRoot) 'current-version'
    if (
        (Test-Path -LiteralPath $currentMarker -PathType Leaf) -and
        -not ((Get-Item -LiteralPath $currentMarker -Force).Attributes -band
            [IO.FileAttributes]::ReparsePoint) -and
        ([IO.File]::ReadAllText($currentMarker)).Trim() -ceq $SrcVersion
    ) {
        Assert-SourceRuntimeIdentity
        Assert-SourceRuntimeIdentity -Payload (Join-Path $snapshotsRoot $SrcVersion)
        $currentCutoverJson = @(
            & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
                slot-cutover `
                -Context $Context `
                -ExpectedMarketplaceId $ExpectedMarketplaceId `
                -ExpectedPluginId agent-machines `
                -ExpectedPayloadRoot $OriginPayloadRoot `
                -ExpectedPayloadVersion $PackageVersion `
                -SnapshotId $SrcVersion `
                -RuntimeVersion $SrcVersion `
                -ExpectedNamespaceGeneration $cellNamespaceGeneration `
                -ExpectedInstallGeneration $cellInstallGeneration `
                -ExpectedCurrentVersion $SrcVersion `
                -DurableHome $DurableHome
        )
        $currentCutoverStatus = $LASTEXITCODE
        try {
            $currentCutover = ($currentCutoverJson -join "`n") | ConvertFrom-Json
        } catch {
            $currentCutover = $null
        }
        if (
            $currentCutoverStatus -ne 0 -or
            $null -eq $currentCutover -or
            [string]$currentCutover.status -cne 'ready'
        ) {
            Write-Fail "selected cell runtime $SrcVersion failed immutable cutover validation"
            exit 1
        }
        . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
        Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
        Write-CellDeployManifest `
            -PluginRoot $pluginRoot `
            -SourcePluginDir $OriginPayloadRoot `
            -SourceVersion $PackageVersion `
            -RuntimeSlot (Join-Path $versionsRoot $SrcVersion) `
            -RuntimeVersion $SrcVersion `
            -ContextPath $Context `
            -MarketplaceId $ExpectedMarketplaceId
        Write-Ok "Runtime version $SrcVersion is already selected in installation cell"
        exit 0
    }
    $snapshotRoot = Join-Path $snapshotsRoot $SrcVersion
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($PluginDir, $snapshotRoot)) {
        try {
            Ensure-CellSnapshot -SnapshotRoot $snapshotRoot
        } catch {
            Write-Fail "cell snapshot publication failed: $_"
            exit 1
        }
        $snapshotInstaller = Join-Path $snapshotRoot 'scripts\init.ps1'
        if (-not (Test-Path -LiteralPath $snapshotInstaller -PathType Leaf)) {
            Write-Fail 'cell snapshot installer is unavailable'
            exit 1
        }
        $env:COPILOT_PLUGIN_STAGED_FROM = $OriginPayloadRoot
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $snapshotInstaller `
            -Action cell-provision `
            -Context $Context `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -DurableHome $DurableHome `
            -OriginPayloadRoot $OriginPayloadRoot
        exit $LASTEXITCODE
    }
    $CellMode = $true
    $VenvDir = Join-Path $versionsRoot $SrcVersion
    if ($env:OS -eq 'Windows_NT') {
        $VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
    } else {
        $VenvPython = Join-Path $VenvDir 'bin/python'
    }
    $LinkDir = $VenvDir
    $LinkPython = $VenvPython
    $env:COPILOT_PLUGIN_STAGED_FROM = $OriginPayloadRoot
    & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
        slot-provision `
        -Context $Context `
        -ExpectedMarketplaceId $ExpectedMarketplaceId `
        -ExpectedPluginId agent-machines `
        -ExpectedPayloadRoot $OriginPayloadRoot `
        -ExpectedPayloadVersion $PackageVersion `
        -SnapshotId $SrcVersion `
        -RuntimeVersion $SrcVersion `
        -DurableHome $DurableHome | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Fail 'cell runtime-slot ownership provisioning failed'
        exit 1
    }
}

$utf8NoBom = New-Object System.Text.UTF8Encoding $false

# Publish a file's content atomically: write to a same-directory temp file,
# then replace/rename into place. Review finding (round 8): `Move-Item -Force`
# does NOT guarantee an atomic replace on every supported PowerShell runtime
# -- notably Windows PowerShell 5.1, whose -Force implementation can delete
# the existing destination before moving the new one in, leaving a brief
# window with NO destination file at all (worse than a torn write for a
# concurrent reader). [System.IO.File]::Replace() IS an atomic NTFS replace;
# use it whenever a destination already exists, and fall back to a plain
# Move-Item (itself an atomic rename when the destination is absent) for a
# genuinely first-ever publish.
#
# NOTE: passing $null (or "") for Replace()'s destinationBackupFileName
# throws "The path is empty" on this codebase's actual runtimes (confirmed
# on both Windows PowerShell 5.1 and pwsh) despite that being the documented
# no-backup form -- give it a real, own-PID-suffixed backup path instead and
# discard it immediately after; Replace() itself is still the atomic step.
#
# NOTE: Replace()/rename can also throw a transient IOException ("used by
# another process") if any reader briefly has the destination open without
# FILE_SHARE_DELETE at that exact instant (a real, if narrow, Windows
# sharing-violation window -- e.g. a concurrent read of the very marker or
# binstub this publishes). Retry briefly rather than treating that as fatal.
function Publish-FileAtomically {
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
                # Review finding (round 9): this is also called from UNLOCKED
                # call sites (e.g. the regular, non-stamp install path), so
                # two racing first-time installs can both pass the Test-Path
                # check above before either publishes. Omit -Force here: a
                # plain Move-Item throws if a concurrent writer created the
                # destination in that gap, instead of silently -Force
                # deleting+recreating the very no-file window this whole
                # helper exists to prevent. Caught below and retried, which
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

# Same-directory atomic copy of an on-disk source file (the resolver files),
# reusing the exact same Replace-or-Move guarantee (and retry) as
# Publish-FileAtomically.
function Copy-FileAtomically {
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestPath
    )
    $fullDest = [IO.Path]::GetFullPath($DestPath)
    $tmp = "$fullDest.tmp-$PID"
    Copy-Item -LiteralPath $SourcePath -Destination $tmp -Force
    for ($attempt = 1; $true; $attempt++) {
        try {
            if (Test-Path -LiteralPath $fullDest) {
                $backup = "$fullDest.bak-$PID"
                [System.IO.File]::Replace($tmp, $fullDest, $backup)
                Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
            } else {
                # Same non-overwriting-move rationale as Publish-FileAtomically.
                Move-Item -LiteralPath $tmp -Destination $fullDest
            }
            return
        } catch {
            if ($attempt -ge 20) { throw }
            Start-Sleep -Milliseconds 15
        }
    }
}

# === install-contract:v3 strip-trampolines -- keep byte-identical across plugins ===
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
    return Get-MachinesBootstrapPython
}

function Get-PayloadHash(
    [long]$MaxEntries = 100000,
    [long]$MaxPathBytes = 4096,
    [long]$MaxContentBytes = 4294967296
) {
    if ($NativeWheelSelection) {
        return (Get-NativeWheelSelection -Python $WheelPython `
            -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-machines' `
            -Expected $NativeWheelSelection).payload_hash
    }
    if ($SourceRuntimeIdentity) {
        Assert-SourceRuntimeIdentity
        return ($SourceRuntimeIdentity | ConvertFrom-Json).runtime_source.assembly_hash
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
    Assert-SourceRuntimeIdentity
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $nativeError = ''
        $helpers = (Invoke-Hidden -FilePath $py `
            -ArgList @('-I', '-B', $vr, '--root', $InstallDir, 'construction-shell', '--shell', 'ps1') `
            -ErrorOutput ([ref]$nativeError) | Out-String)
        if ($nativeError) { [Console]::Error.Write($nativeError) }
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $wheelOptions = Get-NativeWheelConstructionOptions -Profile $WheelProfile `
        -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-machines' `
        -Uv $WheelUv -HealthModule 'agent_machines' -Repair:$Force
    $payloadHash = Get-PayloadHash
    try {
        $script:RuntimeConstructionReuse = Start-RuntimeConstruction `
            -Python $py -Helper $vr -Root $InstallDir -Version $SrcVersion `
            -PayloadHash $payloadHash -LinkName (Split-Path -Leaf $LinkDir) @wheelOptions
    } catch {
        if (-not ($SourceRuntimeIdentity -or $NativeWheelSelection -or $CellMode) -and
            $_.Exception.Message -match 'versioned_runtime: construction admission refused: [^\r\n]+: content-conflict\s*\z') {
            Write-LegacyPayloadConflict -Python $py -Helper $vr -PayloadHash $payloadHash
        }
        throw
    }
    if ($NativeWheelSelection) {
        Set-NativeWheelRuntimeVersion -Root $InstallDir -Version $script:RuntimeConstructionSession.Version
    }
    Assert-SourceRuntimeIdentity
}

function Invoke-VersionedMarkComplete {
    param([string]$PayloadHash = '')
    Assert-SourceRuntimeIdentity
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

function Write-LegacyPayloadConflict {
    param([string]$Python, [string]$Helper, [string]$PayloadHash)
    # Read the validated marker for the diagnostic only; construction owns the refusal.
    $readHash = @'
import runpy, sys
from pathlib import Path
marker = runpy.run_path(sys.argv[1])['read_marker'](Path(sys.argv[2]), sys.argv[3])
print((marker or {}).get('payload_hash', ''))
'@
    $existingHash = 'unavailable'
    try {
        $markerError = ''
        $recorded = Invoke-Hidden -FilePath $Python -ArgList @(
            '-I', '-B', '-c', $readHash, $Helper, $InstallDir, $SrcVersion
        ) -ErrorOutput ([ref]$markerError)
        if ($LASTEXITCODE -eq 0 -and $recorded -match '\A[0-9a-f]{64}\s*\z') {
            $existingHash = $recorded.Trim()
        }
    } catch {
        # A diagnostic read failure must not mask the admission refusal.
    }
    [Console]::Error.WriteLine(
        "Runtime slot versions/$SrcVersion is complete for different payload content.`n" +
        "  Existing payload SHA-256: $existingHash`n" +
        "  Candidate payload SHA-256: $PayloadHash`n" +
        'Use the original release payload or install a newer version. -Force cannot replace a completed slot.'
    )
}

function Deploy-SelfProvisioningBinstub {
    # agent-machines ships a SINGLE self-provisioning .cmd (no .ps1): it is
    # spawned by Copilot as a bare ``command: agent-machines`` stdio MCP server,
    # where a .cmd forwards stdin verbatim (a .ps1 shim does not) and wins
    # PATHEXT/PowerShell resolution. Fast-path the built slot python; if no slot
    # is built yet (a ``stamp`` deferred the venv), provision on first use from
    # the slot-local snapshot (``init.ps1 provision``) then dispatch. Opt out with
    # AGENT_MACHINES_NO_SELFPROVISION=1. POSIX gets its sh shim. (#1393)
    # Co-deploy the canonical resolvers so every launcher resolves identically
    # (uniform-runtime-resolution, #765).
    $binDir = Join-Path $InstallDir 'bin'
    if (-not (Test-Path $binDir)) { New-Item -ItemType Directory -Path $binDir -Force | Out-Null }
    foreach ($r in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        $rSrc = Join-Path $PSScriptRoot $r
        # Review finding (round 8): a plain Copy-Item -Force truncates the
        # destination before copying, so a binstub sourcing this resolver
        # concurrently could read a partial/empty script even though the
        # binstub itself is atomically replaced. Publish atomically instead.
        if (Test-Path $rSrc) { Copy-FileAtomically -SourcePath $rSrc -DestPath (Join-Path $binDir $r) }
    }
    if ($env:OS -ne 'Windows_NT') {
        $stubPath = Join-Path $LocalBin 'agent-machines'
        $stubContent = @"
#!/usr/bin/env bash
export PYTHONUTF8=1
_root="`$HOME/.agent-machines"
AGENT_RT_PY=""
if [ -f "`$_root/bin/resolve-runtime.sh" ]; then AGENT_RT_ROOT="`$_root"; . "`$_root/bin/resolve-runtime.sh"; fi
[ -n "`$AGENT_RT_PY" ] && exec "`$AGENT_RT_PY" -m agent_machines "`$@"
_i="`$(cat "`$_root/payload-dir" 2>/dev/null)/scripts/init.sh"
[ -f "`$_i" ] || _i="`$(ls "`$HOME"/.copilot/installed-plugins/*/agent-machines/scripts/init.sh 2>/dev/null | head -n1)"
if [ -n "`$_i" ] && [ -f "`$_i" ]; then echo "[agent-machines] runtime not provisioned; run: bash \"`$_i\" provision" >&2; else echo "[agent-machines] runtime not provisioned and the installer was not found; re-enable the plugin, then retry." >&2; fi
exit 1
"@
        # Publish atomically -- a reader mid-write must never observe a
        # truncated/torn binstub, nor a brief no-file window on a replace
        # (see Publish-FileAtomically's own rationale above).
        Publish-FileAtomically -Path $stubPath -Content $stubContent -Encoding $utf8NoBom
        Write-Ok "Binstub: $stubPath"
        return
    }
    # Remove any stale .ps1 so it can't shadow the stdio-safe .cmd.
    $ps1Path = Join-Path $LocalBin 'agent-machines.ps1'
    if (Test-Path $ps1Path) { Remove-Item $ps1Path -Force -ErrorAction SilentlyContinue }
    $cmdPath = Join-Path $LocalBin 'agent-machines.cmd'
    $cmdContent = @'
@echo off
setlocal
set "PYTHONUTF8=1"
set "_ROOT=%USERPROFILE%\.agent-machines"
call :_resolve
if not defined _PY goto _prov
"%_PY%" -m agent_machines %*
exit /b %ERRORLEVEL%
:_prov
if defined AGENT_MACHINES_NO_SELFPROVISION goto _nope
set "_SNAP="
if exist "%_ROOT%\payload-dir" set /p _SNAP=<"%_ROOT%\payload-dir"
set "_INST=%_SNAP%\scripts\init.ps1"
if not exist "%_INST%" goto _noinst
set "_ORIGIN="
if exist "%_ROOT%\payload-origin" set /p _ORIGIN=<"%_ROOT%\payload-origin"
if defined _ORIGIN set "COPILOT_PLUGIN_STAGED_FROM=%_ORIGIN%"
echo [agent-machines] runtime not provisioned -- provisioning on first use ^(~30-120s^). Do not kill.>&2
where pwsh >nul 2>&1
if %ERRORLEVEL%==0 (pwsh -NoProfile -ExecutionPolicy Bypass -File "%_INST%" provision 1>&2) else (powershell -NoProfile -ExecutionPolicy Bypass -File "%_INST%" provision 1>&2)
set "COPILOT_PLUGIN_STAGED_FROM="
call :_resolve
if not defined _PY goto _failprov
"%_PY%" -m agent_machines %*
exit /b %ERRORLEVEL%
:_noinst
echo [agent-machines] cannot self-provision: snapshot installer not found.>&2
exit /b 127
:_nope
echo [agent-machines] runtime not provisioned ^(AGENT_MACHINES_NO_SELFPROVISION set^).>&2
exit /b 1
:_failprov
echo [agent-machines] provisioning did not yield a runtime.>&2
exit /b 1
:_resolve
set "_PY="
set "_VER="
if exist "%_ROOT%\current-version" set /p _VER=<"%_ROOT%\current-version"
if defined _VER if exist "%_ROOT%\versions\%_VER%\Scripts\python.exe" set "_PY=%_ROOT%\versions\%_VER%\Scripts\python.exe"
if defined _PY goto :eof
if not exist "%_ROOT%\bin\resolve-runtime.ps1" goto :eof
set "_PSX=powershell"
where pwsh >nul 2>&1
if %ERRORLEVEL%==0 set "_PSX=pwsh"
for /f "usebackq delims=" %%p in (`%_PSX% -NoProfile -ExecutionPolicy Bypass -Command "$env:AGENT_RT_ROOT='%_ROOT%'; . '%_ROOT%\bin\resolve-runtime.ps1'; if ($AgentRtPy) { $AgentRtPy }" 2^>nul`) do set "_PY=%%p"
goto :eof
'@
    Publish-FileAtomically -Path $cmdPath -Content $cmdContent -Encoding $utf8NoBom
    Write-Ok "Binstub: $cmdPath (self-provisioning)"
}

# Serializes full stamps and source-qualified fast stamps against concurrent
# invocations -- e.g. two fresh
# sessions launching their sessionStart hook at nearly the same instant --
# under ONE additional named mutex keyed by the install dir. Every legacy
# action already holds the whole-action .install.lock, including fast stamps.
function Enter-StampLock {
    $stampHash = [BitConverter]::ToString(
        [Security.Cryptography.SHA256]::Create().ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($InstallDir.ToLowerInvariant())
        )
    ).Replace('-', '').Substring(0, 24)
    $stampMutexName = if ($env:OS -eq 'Windows_NT') {
        "Local\CopilotExtensions.AgentMachines.Stamp.$stampHash"
    } else {
        "CopilotExtensions.AgentMachines.Stamp.$stampHash"
    }
    $mutex = New-Object Threading.Mutex($false, $stampMutexName)
    $held = $false
    try {
        $held = $mutex.WaitOne([TimeSpan]::FromSeconds(20))
    } catch [Threading.AbandonedMutexException] {
        $held = $true
    }
    if (-not $held) { $mutex.Dispose(); throw 'Timed out waiting for the agent-machines stamp lock.' }
    return $mutex
}

# Fast entry point (#3303, full-harness-startup-reliability Round 2): deploy
# ONLY the self-provisioning binstub -- no snapshot copy -- so a sessionStart
# hook can call this SYNCHRONOUSLY (sub-second: just a couple of small file
# writes) to guarantee the launcher is on PATH before the hook returns, then
# background the slower full `stamp` (below) for the snapshot copy. Without
# this split, backgrounding the whole `stamp` action left a window where a
# session's very first turn could invoke `agent-machines` before the
# background job had created it (command-not-found race).
#
# KNOWN GAP, deliberately deferred (review round 8): payload-dir and
# payload-origin are each published atomically on their own (see
# Publish-FileAtomically), but the PAIR is not published as one atomic unit --
# a reader could still observe one file's NEW value alongside the other's OLD
# value mid-publish (e.g. a stale dir with a fresh origin). Fixing this
# correctly means either merging both values into one atomically-published
# marker file or having the .cmd/.sh readers take the stamp lock too; both
# markers are read by several OTHER call sites across this plugin
# (invoke-payload-runtime.ps1/.sh, installation-context, receipts, the CLI),
# so redesigning the on-disk format is real, valuable future work but out of
# this short-PR-cycle round's scope -- logged in the effort's Round Ledger.
function Invoke-StampBinstubOnly {
    Assert-SourceRuntimeIdentity
    # Review finding (round 10): Deploy-SelfProvisioningBinstub generates a
    # launcher whose self-provisioning path hardcodes
    # `%USERPROFILE%\.agent-machines` (and `$HOME/.agent-machines` for its
    # POSIX stub) as the marker root -- it does NOT follow a custom
    # -InstallDir. A custom -InstallDir would therefore publish markers the
    # generated launcher can never read, producing a broken (127-on-first-
    # use) binstub. bootstrap-check.ps1's real sessionStart-hook call never
    # passes -InstallDir for this action, so reject it explicitly here
    # rather than silently deploying a launcher that cannot work.
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($InstallDir, $DefaultInstallDir)) {
        Write-Fail "stamp-binstub only supports the default install dir ($DefaultInstallDir) -- the generated launcher hardcodes that root and cannot read markers written to '$InstallDir'."
        exit 1
    }
    # Source stamps additionally share the full stamp's selection mutex.
    # Legacy stamps remain Python-free, under the whole-action transaction.
    $stampMutex = $null
    if ($SourceRuntimeIdentity) { $stampMutex = Enter-StampLock }
    try {
    Assert-SourceRuntimeIdentity
    # The fast legacy path does not need this second mutex. It still requires
    # the shared whole-action transaction, with a one-second admission bound
    # so a blocked session-start stamp refuses rather than outliving its hook.
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    # Review finding: without a usable payload-dir marker, the generated
    # binstub's self-provisioning path (":_prov" in the .cmd) reads an
    # empty %_ROOT%\payload-dir, finds no installer, and exits 127 --
    # even though the binstub itself now exists. Point the marker at a
    # durable payload root as an immediate, correct fallback (see the
    # round-7 comment below for exactly which one and why); the
    # background `stamp` overwrites both markers with the real snapshot
    # path once its copy completes, same as before.
    $payloadDirMarker = Join-Path $InstallDir 'payload-dir'
    $payloadOriginMarker = Join-Path $InstallDir 'payload-origin'
    # Publish atomically (Replace-or-Move via Publish-FileAtomically): a
    # generated binstub reads payload-dir OUTSIDE any lock, so a direct
    # truncating write or a non-atomic Move-Item here could hand a
    # concurrent reader an empty/partial marker and a spurious exit 127.
    # Review finding (round 7): the ORIGINAL fix pointed the marker at
    # $PluginDir -- on a marketplace install this is the per-invocation
    # `.install-stage/<ts>-<pid>/...` copy the install-contract self-stage
    # above creates, NOT a durable location. Once this process exits, a
    # LATER invocation's own self-stage reaper (see the dead-stage-dir
    # cleanup a few hundred lines above) is free to delete this exact
    # stage dir, leaving payload-dir pointing at a missing scripts\init.ps1
    # and a spurious exit 127. $probePayload is the durable original
    # payload root (the marketplace's own installed-plugins singleton, or
    # the value COPILOT_PLUGIN_STAGED_FROM was already re-exec'd with) --
    # it is never a throwaway per-invocation directory, so use it here
    # instead; the background `stamp` still overwrites both markers with
    # the even-more-durable snapshot path once its copy completes.
    #
    # Review finding (round 12): without ANY lock, this fast path can now
    # run concurrently with -- or even AFTER -- a full `stamp` that already
    # published a real `snapshots/<version>` marker, unconditionally
    # overwriting `payload-dir` back to this fallback and silently
    # regressing an already-valid, more-durable snapshot marker to the
    # weaker one. Make the payload-dir write CREATE-ONLY: skip it entirely
    # if the marker already resolves to something with a real
    # scripts\init.ps1 (whether from a concurrent/prior full `stamp` or a
    # concurrent/prior stamp-binstub), so this fast path can never regress
    # an already-valid marker -- it only ever fills in a genuinely missing
    # or broken one. Legacy payload-origin retains its existing independent
    # publication; source publication below binds origin to the selected payload.
    $payloadDirAlreadyValid = $false
    if (Test-Path -LiteralPath $payloadDirMarker -PathType Leaf) {
        try {
            $existingPayloadDir = (Get-Content -LiteralPath $payloadDirMarker -Raw -ErrorAction Stop).Trim()
            if ($existingPayloadDir -and (Test-Path -LiteralPath (Join-Path $existingPayloadDir 'scripts\init.ps1') -PathType Leaf)) {
                $payloadDirAlreadyValid = $true
                if ($SourceRuntimeIdentity) {
                    $existingIdentity = Get-SourceRuntimeIdentity -Payload $existingPayloadDir
                    if ($existingIdentity -cne $SourceRuntimeIdentity -and $existingIdentity -cne '{}') {
                        throw 'Published source payload differs from the selected source; refusing fast-stamp replacement'
                    }
                    $payloadDirAlreadyValid = $existingIdentity -ceq $SourceRuntimeIdentity
                }
            }
        } catch {
            if ($SourceRuntimeIdentity -and $payloadDirAlreadyValid) { throw }
            $payloadDirAlreadyValid = $false
        }
    }
    if ($SourceRuntimeIdentity) {
        $stampPayload = if ($payloadDirAlreadyValid) { $existingPayloadDir } else { $probePayload }
        Assert-SourceRuntimeIdentity -Payload $stampPayload
        Assert-SourceRuntimeIdentity
        $py = Get-BootstrapPython
        if (-not $py) { throw 'Source redirect publication requires a bootstrap Python interpreter' }
        $nativeError = ''
        $result = Invoke-Hidden -FilePath $py -ArgList @(
            '-I', '-B', (Join-Path $PSScriptRoot 'versioned_runtime.py'),
            '--root', $InstallDir, 'publish-redirects', '--payload-dir', $stampPayload,
            '--payload-origin', $probePayload, '--expected-source-identity', $SourceRuntimeIdentity
        ) -ErrorOutput ([ref]$nativeError)
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw "Source redirect publication failed (exit ${code}): $result$nativeError" }
    } else {
        if (-not $payloadDirAlreadyValid) {
            Assert-SourceRuntimeIdentity -Payload $probePayload
            Publish-FileAtomically -Path $payloadDirMarker -Content $probePayload -Encoding $utf8NoBom
        }
        Publish-FileAtomically -Path $payloadOriginMarker -Content $probePayload -Encoding $utf8NoBom
    }
    Deploy-SelfProvisioningBinstub
    } finally {
        if ($stampMutex) {
            [void]$stampMutex.ReleaseMutex()
            $stampMutex.Dispose()
        }
    }
}

function Invoke-Stamp {
    Assert-SourceRuntimeIdentity
    # Fast base install (#1393, snapshot slot model): copy the payload SOURCE
    # into ~/.agent-machines/snapshots/<ver>/, record markers, and deploy the
    # self-provisioning binstub -- deferring the heavy venv build to first use.
    # No venv, no uv; never holds the marketplace payload open (copies from the
    # already self-staged $PluginDir).
    Write-Step 'agent-machines stamp; runtime deferred to first use'
    if (-not $SrcVersion) { Write-Fail 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    # Same round-10 finding as Invoke-StampBinstubOnly above: the generated
    # launcher's marker root is hardcoded, not -InstallDir-aware.
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($InstallDir, $DefaultInstallDir)) {
        Write-Fail "stamp only supports the default install dir ($DefaultInstallDir) -- the generated launcher hardcodes that root and cannot read markers written to '$InstallDir'."
        exit 1
    }
    $stampMutex = Enter-StampLock
    try {
    Assert-SourceRuntimeIdentity
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    $payloadDirMarker = Join-Path $InstallDir 'payload-dir'
    $payloadOriginMarker = Join-Path $InstallDir 'payload-origin'
    # Review finding (round 7): this used to Remove-Item both markers HERE,
    # before the (slow, several-second) snapshot copy below even starts --
    # deleting the marker `stamp-binstub` already published and leaving NONE
    # at all for the entire copy duration. A first-turn invocation racing that
    # window reads a MISSING payload-dir (not merely a stale one) and 127s --
    # exactly the regression this whole two-stage split exists to prevent, and
    # strictly worse than a torn write. Do NOT pre-clear: the atomic
    # Move-Item -Force further below replaces each marker in place only once
    # the new snapshot is actually ready, so the previous usable marker (or,
    # on a genuinely first-ever stamp, the absence of one) is left untouched
    # until then.
    $snapDir = Join-Path (Join-Path $InstallDir 'snapshots') $SrcVersion
    # Review finding (round 9): re-stamping the SAME version (e.g. two
    # first-install sessionStart hooks, one after another) used to
    # unconditionally Remove-Item the existing $snapDir before copying a
    # fresh one -- deleting the snapshot payload-dir STILL advertises as
    # live, well before the marker is switched to anything else, since a
    # reader (the binstub) never takes this mutex. A first-turn invocation
    # racing that window reads a missing scripts\init.ps1 and 127s. Since a
    # re-stamp of the identical $SrcVersion would copy byte-identical
    # content anyway, skip the whole remove+recopy dance when a snapshot for
    # this exact version already looks valid -- the fast, safe, idempotent
    # path -- and only build a fresh one when it's genuinely missing/broken.
    $snapAlreadyValid = Test-Path (Join-Path (Join-Path $snapDir 'scripts') 'init.ps1')
    if ($SourceRuntimeIdentity -and (Get-Item -LiteralPath $snapDir -Force -ErrorAction SilentlyContinue)) {
        if ((Get-Item -LiteralPath $snapDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'Source snapshot must be an ordinary directory'
        }
        Assert-SourceRuntimeIdentity -Payload $snapDir
        $snapAlreadyValid = $true
    }
    if (-not $snapAlreadyValid) {
        $snapTmp = "$snapDir.tmp-$PID"
        if ($SourceRuntimeIdentity) { $snapTmp += "-$([Guid]::NewGuid().ToString('N'))" }
        elseif (Test-Path $snapTmp) { Remove-Item $snapTmp -Recurse -Force -ErrorAction SilentlyContinue }
        New-Item -ItemType Directory -Path $snapTmp -Force | Out-Null
        # Keep released tests: legacy admission hashes the full released payload.
        $exclude = @('.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist', '.pytest_cache', '.mypy_cache')
        if ($SourceRuntimeIdentity) { $exclude = @() }
        Get-ChildItem -LiteralPath $PluginDir -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
            $dst = Join-Path $snapTmp $_.Name
            if ($_.PSIsContainer) {
                Copy-InstallerStageDirectory $_.FullName $dst
            } elseif ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                Copy-Item -LiteralPath $_.FullName -Destination $dst -Force
            } else {
                [IO.File]::Copy($_.FullName, $dst, $true)
            }
        }
        Assert-SourceRuntimeIdentity -Payload $snapTmp
        Assert-SourceRuntimeIdentity
        # A concurrent re-stamp of the SAME version (two first-install hooks
        # racing, neither serialized against the other's Test-Path check
        # above) could have already built $snapDir by now. Rename the
        # now-redundant old copy aside (a directory rename is metadata-only,
        # far faster than the delete this replaces) rather than deleting the
        # live, currently-advertised snapshot outright, then move the fresh
        # copy into place and reap the aside-renamed old one.
        if ($SourceRuntimeIdentity) {
            [IO.Directory]::Move($snapTmp, $snapDir)
        } else {
        if (Test-Path $snapDir) {
            $snapStale = "$snapDir.stale-$PID"
            Rename-Item -LiteralPath $snapDir -NewName (Split-Path -Leaf $snapStale) -ErrorAction SilentlyContinue
        }
        Move-Item -LiteralPath $snapTmp -Destination $snapDir -Force
        Get-ChildItem -LiteralPath (Split-Path -Parent $snapDir) -Directory -Filter "$(Split-Path -Leaf $snapDir).stale-*" -ErrorAction SilentlyContinue |
            ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
        }
    }
    Assert-SourceRuntimeIdentity -Payload $snapDir
    Assert-SourceRuntimeIdentity
    # Same atomic-publish rationale as Invoke-StampBinstubOnly above: a
    # generated binstub reads payload-dir outside this stamp mutex.
    if ($SourceRuntimeIdentity) {
        $py = Get-BootstrapPython
        if (-not $py) { throw 'Source redirect publication requires a bootstrap Python interpreter' }
        $nativeError = ''
        $result = Invoke-Hidden -FilePath $py -ArgList @(
            '-I', '-B', (Join-Path $PSScriptRoot 'versioned_runtime.py'),
            '--root', $InstallDir, 'publish-redirects', '--payload-dir', $snapDir,
            '--version', $SrcVersion, '--payload-origin', $probePayload,
            '--expected-source-identity', $SourceRuntimeIdentity
        ) -ErrorOutput ([ref]$nativeError)
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw "Source redirect publication failed (exit ${code}): $result$nativeError" }
    } else {
        Publish-FileAtomically -Path $payloadOriginMarker -Content $probePayload -Encoding $utf8NoBom
        Publish-FileAtomically -Path $payloadDirMarker -Content $snapDir -Encoding $utf8NoBom
        [System.IO.File]::WriteAllText((Join-Path $InstallDir 'stamped-version'), $SrcVersion, $utf8NoBom)
    }
    Write-Ok "Snapshot: $snapDir"
    Deploy-SelfProvisioningBinstub
    Write-Ok 'Stamped: agent-machines binstub on PATH; runtime provisions on first use.'
    } finally {
        [void]$stampMutex.ReleaseMutex()
        $stampMutex.Dispose()
    }
}

if ($Action -eq 'stamp-binstub') { Invoke-StampBinstubOnly; exit 0 }
if ($Action -eq 'stamp') { Invoke-Stamp; exit 0 }

if ($Action -in @('install', 'init', 'provision', 'cell-provision')) {
    . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
    Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
}
# -- Preflight checks --------------------------------------------------

Write-Step 'agent-machines init'

if (-not (Test-Path $PkgSrcDir)) {
    Write-Fail "Package source not found at $PkgSrcDir"
    Write-Host "  Are you running this from the correct plugin directory?"
    exit 1
}

$pythonCmd = Get-MachinesBootstrapPython
Write-Ok "Python: $pythonCmd"

# -- 1. Create directories ---------------------------------------------

foreach ($dir in @($InstallDir)) {
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
}
if (-not $CellMode -and -not (Test-Path $LocalBin)) {
    New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null
}
Write-Ok "Directories: $InstallDir"

# -- 1b. Deploy the session-start hook (version-gated runtime reconcile) --
# hooks.json runs ~/.agent-machines/bin/bootstrap-check.ps1 at session start; it
# re-runs this installer only when the deployed version drifts from the payload.
if (-not $CellMode) {
    $BinHookDir = Join-Path $InstallDir 'bin'
    if (-not (Test-Path $BinHookDir)) { New-Item -ItemType Directory -Path $BinHookDir -Force | Out-Null }
    foreach ($h in @('killswitch_mutation.py', 'bootstrap-check.ps1', 'bootstrap-check.sh', 'bootstrap-killswitch-json-query.awk', 'bootstrap-killswitch-uv.sh', 'bootstrap-killswitch-python-version.txt', 'bootstrap-killswitch-guard.ps1', 'bootstrap-killswitch-guard.sh')) {
        $hSrc = Join-Path $PSScriptRoot $h
        if (Test-Path $hSrc) { Copy-Item $hSrc (Join-Path $BinHookDir $h) -Force }
    }
    Write-Ok "Session-start hook: $BinHookDir\bootstrap-check.ps1"
}

# -- 2. Create venv ----------------------------------------------------

try {
[void](Invoke-VersionedSlotClean)
if (-not $script:RuntimeConstructionReuse) {
if ($Force -or -not (Test-Path $VenvPython)) {
    . (Join-Path (Get-MachinesInstallerSupport) 'bootstrap-uv.ps1')
    . (Join-Path (Get-MachinesInstallerSupport) 'installer-engine.ps1')
    $runtimeUv = if ($WheelProfile) { $WheelUv } else { $script:MachinesInstallerSelection.Uv }
    $runtimeEnvironment = Get-UvBootstrapEnvironment
    $runtimeEnvironment.UV_CONFIG_FILE = $null
    $runtimeEnvironment.UV_NO_CONFIG = '1'
    $originalRuntimeEnvironment = @{}
    try {
        foreach ($name in $runtimeEnvironment.Keys) {
            $originalRuntimeEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            if ($null -eq $runtimeEnvironment[$name]) {
                Remove-Item -LiteralPath "Env:\$name" -ErrorAction SilentlyContinue
            } else {
                [Environment]::SetEnvironmentVariable($name, $runtimeEnvironment[$name], 'Process')
            }
        }
        if (-not (New-SignedVenv -VenvDir $VenvDir -VenvPython $VenvPython `
            -PythonVersion '3.12' -UvCommand $runtimeUv)) {
            throw 'Managed application environment construction failed.'
        }
    } finally {
        foreach ($name in $originalRuntimeEnvironment.Keys) {
            if ($null -eq $originalRuntimeEnvironment[$name]) {
                Remove-Item -LiteralPath "Env:\$name" -ErrorAction SilentlyContinue
            } else {
                [Environment]::SetEnvironmentVariable($name, $originalRuntimeEnvironment[$name], 'Process')
            }
        }
    }
    if (-not (Test-Path $VenvPython)) {
        Write-Fail "Venv creation failed -- $VenvPython not found"
        exit 1
    }
    Write-Ok 'Venv created'
} else {
    Write-Skip 'Venv already exists'
}

# -- 2b. Preinstall uv-editable canonical libs (non-uv fallback) -------
# `agent-dropin-registry`/`agent-plugin-resolve`/`agent-plugin-activation`/
# `agent-procutil` and the shared machine transport dependencies are
# `uv`-editable canonical references (vendor-pointer-
# generalization effort, Phase 1: no local copy in a dev checkout at all).
# When `uv` is unavailable, the fallback below uses bare `python -m pip
# install`, which does NOT honor `[tool.uv.sources]` -- without a
# preinstall, that path cannot resolve these dependencies and may instead
# try (and fail) to resolve same-named index packages. `plugin-activation`
# is installed LAST since it imports `dropin_registry`/`plugin_resolve` at
# module load time.
$haveUv = [bool](Get-Command uv -ErrorAction SilentlyContinue)
foreach ($lib in @(
    @{ Dir = 'dropin-registry'; Pkg = 'agent-dropin-registry' },
    @{ Dir = 'plugin-resolve'; Pkg = 'agent-plugin-resolve' },
    @{ Dir = 'agent-procutil'; Pkg = 'agent-procutil' },
    @{ Dir = 'remote-login-shell'; Pkg = 'agent-remote-login-shell' },
    @{ Dir = 'machine-transport'; Pkg = 'agent-machine-transport' },
    @{ Dir = 'installation-context'; Pkg = 'agent-installation-context' },
    @{ Dir = 'installer-readiness'; Pkg = 'agent-installer-readiness' },
    @{ Dir = 'cli-core'; Pkg = 'agent-cli-core' },
    @{ Dir = 'killswitch'; Pkg = 'agent-killswitch' },
    @{ Dir = 'plugin-activation'; Pkg = 'agent-plugin-activation' }
)) {
    $libDir = Join-Path $PluginDir "libs\$($lib.Dir)"
    if (-not (Test-Path (Join-Path $libDir 'pyproject.toml'))) {
        if ($SourceRuntimeIdentity) { throw "Source-qualified payload is missing its materialized library: $($lib.Dir)" }
        $libDir = Join-Path $PluginDir "..\..\libs\$($lib.Dir)"
    }
    if (Test-Path (Join-Path $libDir 'pyproject.toml')) {
        if (-not $haveUv) {
            $prevEAP = $ErrorActionPreference
            try {
                $ErrorActionPreference = 'Continue'
                & $VenvPython -I -B (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython --quiet "$libDir" 2>&1 | Out-Null
                $libExit = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $prevEAP
            }
            if ($libExit -ne 0) {
                Write-Fail "$($lib.Dir) library install failed"
                exit 1
            }
            Write-Ok "$($lib.Dir) installed"
        }
    }
}

# -- 3. Install the package into the venv (uv pip install) -------------

$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
# Pre-strip any locked console-script trampoline so uv can overwrite it (os err 5).
Remove-ConsoleTrampolines -VenvDir $VenvDir
if (Get-Command uv -ErrorAction SilentlyContinue) {
    if ($CellMode) {
        & $VenvPython -I -B (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython "$PluginDir" --quiet 2>&1 |
            ForEach-Object { Write-Host $_ }
    } else {
        & $VenvPython -I -B (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython "$PluginDir" --quiet 2>&1 | Out-Null
    }
} else {
    if ($CellMode) {
        & $VenvPython -I -B (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython --quiet "$PluginDir" 2>&1 |
            ForEach-Object { Write-Host $_ }
    } else {
        & $VenvPython -I -B (Join-Path $PSScriptRoot 'installer_dependency_policy.py') --uv uv -- --python $VenvPython --quiet "$PluginDir" 2>&1 | Out-Null
    }
}
$pkgResult = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
if ($pkgResult -ne 0) {
    Write-Fail 'Failed to install agent-machines package into venv'
    exit 1
}

# Strip the uv-regenerated console-script trampoline(s) (SAC-blocked, unused).
Remove-ConsoleTrampolines -VenvDir $VenvDir
Write-Ok 'Package installed: agent-machines'

}

# === install-contract:v3 versioned-venv activate -- keep byte-identical across plugins ===
if ($VersionedRuntime) {
    # Point the stable `.venv` link at this version's freshly-built slot, moving a
    # legacy real `.venv` aside on the first migration. Run via the slot's own
    # python (stdlib-only helper); a CLI plugin has no daemon holding the link, so
    # the swap is immediately safe.
    $VrScript = Join-Path $PSScriptRoot 'versioned_runtime.py'
    # Health-gate: never swap the stable `.venv` link onto a slot whose package
    # does not import -- a broken build must not become the live runtime.
    $prevEAP = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $VenvPython -B -c 'import agent_machines' 2>$null
        $healthExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($healthExit -ne 0) {
        Write-Fail "Fresh runtime slot failed its health gate (versions/$SrcVersion) -- not activating"
        exit 1
    }
    if (-not (Invoke-VersionedMarkComplete)) { exit 1 }
    Assert-SourceRuntimeIdentity
    if ($CellMode) {
        & $probeHost -NoProfile -ExecutionPolicy Bypass -File $slotRunner `
            slot-complete `
            -Context $Context `
            -ExpectedMarketplaceId $ExpectedMarketplaceId `
            -ExpectedPluginId agent-machines `
            -ExpectedPayloadRoot $OriginPayloadRoot `
            -ExpectedPayloadVersion $PackageVersion `
            -SnapshotId $SrcVersion `
            -RuntimeVersion $SrcVersion `
            -DurableHome $DurableHome | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Fail 'Cell runtime completion publication failed'
            exit 1
        }
        $currentMarker = Join-Path $InstallDir 'current-version'
        $cutoverArgs = @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $slotRunner,
            'slot-cutover',
            '-Context', $Context,
            '-ExpectedMarketplaceId', $ExpectedMarketplaceId,
            '-ExpectedPluginId', 'agent-machines',
            '-ExpectedPayloadRoot', $OriginPayloadRoot,
            '-ExpectedPayloadVersion', $PackageVersion,
            '-SnapshotId', $SrcVersion,
            '-RuntimeVersion', $SrcVersion,
            '-ExpectedNamespaceGeneration', $cellNamespaceGeneration,
            '-ExpectedInstallGeneration', $cellInstallGeneration,
            '-DurableHome', $DurableHome
        )
        if (
            (Test-Path -LiteralPath $currentMarker -PathType Leaf) -and
            -not ((Get-Item -LiteralPath $currentMarker -Force).Attributes -band
                [IO.FileAttributes]::ReparsePoint)
        ) {
            $cutoverArgs += @(
                '-ExpectedCurrentVersion',
                ([IO.File]::ReadAllText($currentMarker)).Trim()
            )
        } else {
            $cutoverArgs += '-ExpectCurrentAbsent'
        }
        & $probeHost @cutoverArgs | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Fail 'Cell runtime-slot cutover failed'
            exit 1
        }
        Write-Ok "Runtime version $SrcVersion selected in installation cell"
    } else {
        # Capture the currently-active version so gc can retain it as previous-good.
        # Under Windows PowerShell 5.1, redirecting native stderr (2>$null / 2>&1)
        # while $ErrorActionPreference = 'Stop' turns any stderr line into a
        # terminating NativeCommandError even on exit 0; relax temporarily and
        # check $LASTEXITCODE explicitly.
        $prevEAP = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $PrevVersion = ("" + (& $VenvPython $VrScript --root $InstallDir --link-name '.venv' current 2>$null)).Trim()
            & $VenvPython $VrScript --root $InstallDir --link-name '.venv' activate $SrcVersion --no-link 2>&1 | Out-Null
            $activateExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEAP
        }
        if ($activateExit -ne 0) {
            Write-Fail "Failed to activate versioned venv (.venv -> versions/$SrcVersion)"
            exit 1
        }
        Write-Ok "Runtime version $SrcVersion active (.venv -> versions/$SrcVersion)"
        # GC superseded version slots, keeping the current + previous-good and any
        # slot with a live process (--protect-pids), so old versions do not pile up.
        $prevEAP = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $gcArgs = @($VrScript, '--root', $InstallDir, '--link-name', '.venv', 'gc', '--protect-pids')
            if ($PrevVersion) { $gcArgs += @('--keep', $PrevVersion) }
            & $VenvPython @gcArgs 2>&1 |
                ForEach-Object { Write-Host "  ...    gc: $_" -ForegroundColor DarkGray }
        } finally {
            $ErrorActionPreference = $prevEAP
        }
    }
}
# === end install-contract:v3 versioned-venv activate ===

# -- 4. Deploy binstub -------------------------------------------------

if (-not $CellMode) {
    if (-not $SourceRuntimeIdentity) { Assert-SourceRuntimeIdentity }
    Deploy-SelfProvisioningBinstub
}

# -- 5. Write deploy manifest ------------------------------------------

# Unified schema_version 3 manifest (install-contract): records the source
# footprint (marketplace vs local) so deploys are auditable like the siblings.
$manifestPath = Join-Path $InstallDir 'deploy-manifest.json'
$sourcePluginDir = if ($CellMode) { $OriginPayloadRoot } elseif ($SourceRuntimeIdentity) {
    $script:SourceManifestPath
} else { $PluginDir }
$kind = Get-SourceKind -PluginPath $sourcePluginDir
$ver = if ($SourceRuntimeIdentity) { $PackageVersion } else { '0.0.0' }
$pyproj = Join-Path $PluginDir 'pyproject.toml'
if (-not $SourceRuntimeIdentity -and (Test-Path $pyproj)) {
    $verLine = Select-String -Path $pyproj -Pattern '^\s*version\s*=' | Select-Object -First 1
    if ($verLine) { $ver = ($verLine.Line -replace '.*=\s*"([^"]+)".*', '$1') }
}
$commit = $null; $branch = $null; $dirty = $false
if ($kind -eq 'local') {
    $repoRoot = Split-Path -Parent (Split-Path -Parent $sourcePluginDir)
    $git = if ($SourceRuntimeIdentity) { $script:SourceManifestGit } else { Get-GitInfo -Path $repoRoot }
    $commit = $git.commit; $branch = $git.branch; $dirty = $git.dirty
}
if ($CellMode) {
    Write-CellDeployManifest `
        -PluginRoot $InstallDir `
        -SourcePluginDir $sourcePluginDir `
        -SourceVersion $ver `
        -RuntimeSlot $VenvDir `
        -RuntimeVersion $SrcVersion `
        -ContextPath $Context `
        -MarketplaceId $ExpectedMarketplaceId
    Write-Ok "Deploy manifest written (source: $kind)"
} else {
    $manifest = [ordered]@{
        schema_version = 3
        service        = 'agent-machines'
        runtime_version = $SrcVersion
        deployed_at    = (Get-Date -Format 'o')
        deployed_by    = "$($env:COMPUTERNAME.ToLower())-windows"
        source         = [ordered]@{
            kind    = $kind
            path    = ($sourcePluginDir -replace '\\', '/')
            repo    = 'copilot-extensions'
            plugin  = 'agent-machines'
            version = $ver
            commit  = $commit
            branch  = $branch
            dirty   = $dirty
        }
        venv           = ($LinkDir -replace '\\', '/')
        runtime        = 'python'
    }
    $tmp = "$manifestPath.tmp"
    if (-not $SourceRuntimeIdentity) { Assert-SourceRuntimeIdentity }
    if ($SourceRuntimeIdentity) {
        ($SourceRuntimeIdentity | ConvertFrom-Json).PSObject.Properties | ForEach-Object {
            $manifest[$_.Name] = $_.Value
        }
    }
    if ($env:COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN) {
        $publicationProject = if ($env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT) {
            $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT
        } else { (Get-Location).Path }
        $result = Invoke-Hidden -FilePath $pythonCmd -ArgList @(
            '-I', '-B', '-X', 'utf8', (Join-Path $PluginDir 'scripts/command_binding.py'),
            '--payload-root', $PluginDir, '--source-payload-root', $sourcePluginDir,
            '--plugin-id', 'agent-machines', '--legacy-root', $InstallDir,
            '--project-root', $publicationProject, '--publish-legacy', '--write-manifest'
        ) -InputText ($manifest | ConvertTo-Json -Depth 8 -ErrorAction Stop)
        if ($LASTEXITCODE -ne 0) {
            throw "Command ownership validation refused Machines source manifest publication: $result"
        }
    } else {
        $manifest | ConvertTo-Json -Depth 4 | Set-Content -Path $tmp -Encoding UTF8
        Move-Item -Force -Path $tmp -Destination $manifestPath
    }
    Write-Ok "Deploy manifest written (source: $kind)"
}

# -- 6. Verify ----------------------------------------------------------

$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
$importOk = $false
for ($i = 0; $i -lt 3; $i++) {
    & $VenvPython -B -c 'import agent_machines' 2>$null
    if ($LASTEXITCODE -eq 0) { $importOk = $true; break }
    Start-Sleep -Seconds 1
}
$ErrorActionPreference = $prevEAP
if ($importOk) {
    Write-Ok 'Verification: module imports successfully'
} else {
    Write-Fail 'Verification: module import failed'
    exit 1
}

# Ensure ~/.local/bin is on PATH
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

if ($CellMode) {
    Write-Host '  Runtime is ready through the owning payload command.' -ForegroundColor DarkGray
} else {
    Write-Host '  Try: agent-machines version' -ForegroundColor DarkGray
}
exit 0

} finally {
    if (Get-Command Stop-RuntimeConstruction -ErrorAction SilentlyContinue) {
        Stop-RuntimeConstruction
    }
}
} finally {
    if ($legacyTransaction) { $legacyTransaction.Dispose() }
}
} finally {
    if ($null -eq $originalBootstrapPython) {
        Remove-Item Env:\COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON -ErrorAction SilentlyContinue
    } else {
        $env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON = $originalBootstrapPython
    }
    if ($null -eq $originalInstallDeadline) {
        Remove-Item Env:\AGENT_MACHINES_INSTALL_DEADLINE_SEC -ErrorAction SilentlyContinue
    } else {
        $env:AGENT_MACHINES_INSTALL_DEADLINE_SEC = $originalInstallDeadline
    }
}
