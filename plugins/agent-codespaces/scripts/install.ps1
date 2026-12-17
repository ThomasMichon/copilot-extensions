<#
.SYNOPSIS
    Agent Codespaces - standardized installer interface.

.DESCRIPTION
    Manages the agent-codespaces infrastructure lifecycle: install, uninstall,
    status, update.

    Runtime (venv, package, ssh-manager) lives at ~/.agent-codespaces/.
    Binstub goes to ~/.local/bin/.

    Run from the repo root:
      pwsh -File plugins\agent-codespaces\scripts\install.ps1 install
      pwsh -File plugins\agent-codespaces\scripts\install.ps1 status

.PARAMETER Action
    Lifecycle action to perform. task-retire removes only the owned scheduling
    registration, without selecting incoming runtime code.

.PARAMETER Force
    Overwrite without confirmation.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'uninstall', 'status', 'update', 'stamp', 'provision', 'dev', 'task-retire')]
    [string]$Action = 'status',

    [string]$InstallDir,

    [switch]$Force,

    # Preview mode for uninstall/task-retire: print what WOULD be removed
    # without touching the filesystem, scheduled task, or SSH connections.
    [switch]$DryRun,
    [string]$WheelProfile,
    [string]$WheelDirectory,
    [string]$WheelPython,
    [string]$WheelUv
)

Set-StrictMode -Version Latest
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
. (Join-Path $PSScriptRoot 'installer-bootstrap.ps1')
$script:CodespacesInstallerSelection = $null
if (-not $WheelProfile -and $env:OS -eq 'Windows_NT' -and
    $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1' -and
    $Action -in @('install', 'update', 'provision')) {
    Initialize-CodespacesBootstrap -Operation Prepare
    $env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON = $script:CodespacesInstallerSelection.Python
}

if ($env:OS -eq 'Windows_NT' -and
    $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1' -and
    $Action -in @('install', 'update', 'provision', 'uninstall') -and
    -not ($Action -eq 'uninstall' -and $DryRun)) {
    $driverPayload = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $driverRoot = if ($InstallDir) { [IO.Path]::GetFullPath($InstallDir) }
        else { Join-Path $env:USERPROFILE '.agent-codespaces' }
    $driverOptions = @()
    foreach ($name in @('Force', 'DryRun')) {
        if ($PSBoundParameters.ContainsKey($name) -and [bool]$PSBoundParameters[$name]) {
            $driverOptions += $name
        }
    }
    $driverBootstrapPython = if ($script:CodespacesInstallerSelection) {
        $script:CodespacesInstallerSelection.Python
    } else { '' }
    $driverEntry = Enter-NativeInstallerDriver -Payload $driverPayload -Root $driverRoot `
        -Plugin 'agent-codespaces' -Action $Action -Options $driverOptions `
        -WheelProfile $WheelProfile -WheelDirectory $WheelDirectory -WheelPython $WheelPython -WheelUv $WheelUv `
        -BootstrapPython $driverBootstrapPython
    if (-not $driverEntry.Participant -or $driverEntry.ExitCode -ne 0) { exit $driverEntry.ExitCode }
    $driverPython = $driverEntry.Python
    $driverArguments = $driverEntry.Arguments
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


# -- Load shared utilities (if available) --------------------------------

$serviceUtilsPath = Join-Path $PSScriptRoot 'service-utils.ps1'
$hasServiceUtils = Test-Path $serviceUtilsPath
if ($hasServiceUtils) {
    . $serviceUtilsPath
} else {
    # Inline minimal helpers when service-utils.ps1 is not present
    function Write-ServiceOk      { param([string]$Msg) Write-Host "  [OK]   $Msg" -ForegroundColor Green }
    function Write-ServiceChanged { param([string]$Msg) Write-Host "  [->]   $Msg" -ForegroundColor Yellow }
    function Write-ServiceSkipped { param([string]$Msg) Write-Host "  [SKIP] $Msg" -ForegroundColor Cyan }
    function Write-ServiceWarn    { param([string]$Msg) Write-Host "  [WARN] $Msg" -ForegroundColor Yellow }
    function Write-ServiceErr     { param([string]$Msg) Write-Host "  [FAIL] $Msg" -ForegroundColor Red }
    function Write-ServiceHeader  { param([string]$Name) Write-Host "`n=== $Name ===" -ForegroundColor Cyan }
    function Ensure-InstallDir    { param([string]$Dir) if (-not (Test-Path $Dir)) { New-Item -ItemType Directory -Path $Dir -Force | Out-Null } }
}

function Write-Ok   { param([string]$Msg) Write-ServiceOk $Msg }
function Write-Warn { param([string]$Msg) Write-ServiceWarn $Msg }
function Write-Fail { param([string]$Msg) Write-ServiceErr $Msg }
function Write-Step { param([string]$Msg) Write-Host "  ...    $Msg" }

. (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine\installer-engine.ps1')

# -- Metadata -------------------------------------------------------------

$ServiceName     = 'Agent Codespaces'
if (-not $InstallDir) {
    $InstallDir = Join-Path $env:USERPROFILE '.agent-codespaces'
}
$LocalBin        = Join-Path $env:USERPROFILE '.local\bin'
$ScriptDir       = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir       = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$RepoRoot        = (Resolve-Path (Join-Path $PluginDir '..\..')).Path

$VenvDir         = Join-Path $InstallDir '.venv'
$VenvPython      = Join-Path $VenvDir 'Scripts\python.exe'

$OwnerTaskName = 'agent-codespaces-owner'
. (Join-Path $PSScriptRoot 'windows-scheduled-task.ps1')
if ($Action -eq 'task-retire') {
    $InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
    Remove-OwnerScheduledTaskOnly
    Write-ServiceOk 'task-only retirement complete; owner process and state retained'
    return
}

# === install-contract:v3 versioned-venv (agent-codespaces: .venv-as-junction) ===
# Immutable per-version runtime (#581). Build the venv into versions/<version>
# and make the historical `.venv` path a junction into it, so the binstubs and
# deploy-manifest resolve through the link unchanged. agent-codespaces is a CLI
# (its SSH ControlMasters are ssh.exe, not python -- they don't lock the venv), so
# no process to drain. LinkDir/LinkPython is the stable `.venv` path;
# VenvDir/VenvPython is the versions/<v> slot (build + health-gate). ALWAYS
# versioned -- the env opt-out (COPILOT_EXT_NO_VERSIONED / AGENT_CODESPACES_VERSIONED)
# and the legacy in-place fork are retired; the code below reads neither var.
# scripts/versioned_runtime.py owns the swap + migration + gc.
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

function Test-CodespacesRuntime {
    param([Parameter(Mandatory)][string]$Python)
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { return $false }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = 1
        & $Python -I -B -m agent_codespaces --help 2>&1 | Out-Null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

function Invoke-VersionedActivate {
    Assert-SourceRuntime
    <# CLI (no daemon): health-gate the freshly-built slot, swap the stable `.venv`
       junction onto it (first migration moves a legacy real `.venv` aside), then
       gc old slots keeping current + the previous-good. Returns $false on failure.
       No-op ($true) in legacy mode. #>
    if (-not $VersionedRuntime) { return $true }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path $VenvPython) { $VenvPython } else { $LinkPython }
    if (-not (Test-Path $py)) {
        Write-ServiceErr "Fresh runtime slot has no interpreter (versions/$SrcVersion)"
        return $false
    }
    if (-not (Test-CodespacesRuntime -Python $py)) {
        Write-ServiceErr "Fresh runtime slot failed its module launch health gate (versions/$SrcVersion) -- not activating"
        return $false
    }
    if (-not (Invoke-VersionedMarkComplete)) { return $false }
    $prev = (& $py $vr --root $InstallDir --link-name '.venv' current 2>$null); $prev = ("$prev").Trim()
    # Source manifest inputs are captured before activation.
    if ($script:SourceRuntimeIdentity) {
        $script:SourceManifestHash = Get-PayloadHash
        $script:SourceManifestGit = Get-GitInfo -Path $RepoRoot
    }
    Assert-SourceRuntime
    & $py $vr --root $InstallDir --link-name '.venv' activate $SrcVersion --no-link 2>&1 |
        ForEach-Object { Write-ServiceChanged $_ }
    if ($LASTEXITCODE -ne 0) {
        Write-ServiceErr "Failed to activate versioned venv (.venv -> versions/$SrcVersion)"
        return $false
    }
    Write-ServiceOk "Runtime version $SrcVersion active (.venv -> versions/$SrcVersion)"
    $prevEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $gcArgs = @($vr, '--root', $InstallDir, '--link-name', '.venv', 'gc', '--protect-pids')
    if ($prev) { $gcArgs += @('--keep', $prev) }
    if ($SrcVersion -ne $SourceVersion) { $gcArgs += @('--keep', $SourceVersion) }
    & $LinkPython @gcArgs 2>&1 | ForEach-Object { Write-ServiceChanged "gc: $_" }
    $ErrorActionPreference = $prevEAP
    return $true
}
# === end install-contract:v3 versioned-venv ===
# Note: the Windows console-script exe (Scripts\agent-codespaces.exe) is
# deliberately stripped post-install (SAC-blocked); all invocation goes through
# "$VenvPython -m agent_codespaces". Do not reintroduce an exe-path dependency.
# ssh-manager dir (contains pyproject.toml): plugin-vendored (marketplace
# layout) or repo-root (git checkout layout).
$SshMgrDir       = Join-Path $PluginDir 'libs\ssh-manager'
if (-not (Test-Path (Join-Path $SshMgrDir 'pyproject.toml'))) {
    $SshMgrDir   = Join-Path $RepoRoot 'libs\ssh-manager'
}
# credential-relay dir (vendored like ssh-manager): plugin-vendored or repo-root.
$CredRelayDir    = Join-Path $PluginDir 'libs\credential-relay'
if (-not (Test-Path (Join-Path $CredRelayDir 'pyproject.toml'))) {
    $CredRelayDir = Join-Path $RepoRoot 'libs\credential-relay'
}
# config-migrate dir (vendored like ssh-manager): plugin-vendored or repo-root.
$CfgMigrateDir   = Join-Path $PluginDir 'libs\config-migrate'
if (-not (Test-Path (Join-Path $CfgMigrateDir 'pyproject.toml'))) {
    $CfgMigrateDir = Join-Path $RepoRoot 'libs\config-migrate'
}
# zdd dir (uv-editable canonical reference in a dev checkout, real copy in a
# materialized release payload): plugin-vendored or repo-root.
$ZddDir          = Join-Path $PluginDir 'libs\zdd'
if (-not (Test-Path (Join-Path $ZddDir 'pyproject.toml'))) {
    $ZddDir = Join-Path $RepoRoot 'libs\zdd'
}
# venue-copilot dir (uv-editable canonical reference in a dev checkout, real
# copy in a materialized release payload): plugin-vendored or repo-root.
$VenueCopilotDir = Join-Path $PluginDir 'libs\venue-copilot'
if (-not (Test-Path (Join-Path $VenueCopilotDir 'pyproject.toml'))) {
    $VenueCopilotDir = Join-Path $RepoRoot 'libs\venue-copilot'
}
# session-liveness-probe dir (uv-editable canonical reference in a dev
# checkout, real copy in a materialized release payload): plugin-vendored or
# repo-root.
$SessionLivenessProbeDir = Join-Path $PluginDir 'libs\session-liveness-probe'
if (-not (Test-Path (Join-Path $SessionLivenessProbeDir 'pyproject.toml'))) {
    $SessionLivenessProbeDir = Join-Path $RepoRoot 'libs\session-liveness-probe'
}
# single-instance-lease dir (uv-editable canonical reference in a dev
# checkout, real copy in a materialized release payload): plugin-vendored or
# repo-root.
$SingleInstanceLeaseDir = Join-Path $PluginDir 'libs\single-instance-lease'
if (-not (Test-Path (Join-Path $SingleInstanceLeaseDir 'pyproject.toml'))) {
    $SingleInstanceLeaseDir = Join-Path $RepoRoot 'libs\single-instance-lease'
}
# remote-login-shell dir (uv-editable canonical reference in a dev checkout,
# real copy in a materialized release payload): plugin-vendored or repo-root.
$RemoteLoginShellDir = Join-Path $PluginDir 'libs\remote-login-shell'
if (-not (Test-Path (Join-Path $RemoteLoginShellDir 'pyproject.toml'))) {
    $RemoteLoginShellDir = Join-Path $RepoRoot 'libs\remote-login-shell'
}
$UpdateDriverDir = Join-Path $PluginDir 'libs\update-driver'
if (-not (Test-Path (Join-Path $UpdateDriverDir 'pyproject.toml'))) {
    $UpdateDriverDir = Join-Path $RepoRoot 'libs\update-driver'
}
# process-telemetry dir (optional consumer-telemetry command route): plugin-
# vendored in a materialized release payload, repo-root in a dev checkout.
$ProcessTelemetryDir = Join-Path $PluginDir 'libs\process-telemetry'
if (-not (Test-Path (Join-Path $ProcessTelemetryDir 'pyproject.toml'))) {
    $ProcessTelemetryDir = Join-Path $RepoRoot 'libs\process-telemetry'
}
$CliCoreDir = Join-Path $PluginDir 'libs\cli-core'
if (-not (Test-Path (Join-Path $CliCoreDir 'pyproject.toml'))) {
    $CliCoreDir = Join-Path $RepoRoot 'libs\cli-core'
}
$KillswitchDir = Join-Path $PluginDir 'libs\killswitch'
if (-not (Test-Path (Join-Path $KillswitchDir 'pyproject.toml'))) {
    $KillswitchDir = Join-Path $RepoRoot 'libs\killswitch'
}

$DeploySourcePaths = @('plugins/agent-codespaces/')
$InstallerRelPath  = 'plugins/agent-codespaces/scripts/install.ps1'

# -- Helpers ---------------------------------------------------------------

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
# A runtime footprint's source is inferred from where the installer runs.
# Vendored under the Copilot CLI installed-plugins dir => marketplace;
# anything else (a git checkout) => local.
# === install-contract:v4 marker/toss helpers (#935) ===
function Get-BootstrapPython {
    if ($WheelProfile) { return $WheelPython }
    if (-not $script:CodespacesInstallerSelection) { Initialize-CodespacesBootstrap -Operation Inspect }
    return $script:CodespacesInstallerSelection.Python
}

function Invoke-VersionedRuntime {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython
    $previousErrorAction = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($py) {
            $output = (& $py -I -B $vr @Arguments 2>&1 | Out-String -Width 4096).Trim()
            return [pscustomobject]@{ ExitCode = $LASTEXITCODE; Output = $output }
        }
        return [pscustomobject]@{ ExitCode = 127; Output = 'prepared managed installer Python is unavailable' }
    } finally {
        $ErrorActionPreference = $previousErrorAction
    }
}

function Get-PayloadHash {
    if ($NativeWheelSelection) {
        return (Get-NativeWheelSelection -Python $WheelPython `
            -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-codespaces' `
            -Expected $NativeWheelSelection).payload_hash
    }
    <# Cheap payload fingerprint for the completion marker (#935): sha256 of
       pyproject.toml + the vendored-lib version set. Never throws -> '' on error. #>
    try {
        $parts = @()
        $pp = Join-Path $PluginDir 'pyproject.toml'
        if (Test-Path $pp) { $parts += (Get-Content $pp -Raw) }
        $libs = Join-Path $PluginDir 'libs'
        if (Test-Path $libs) {
            Get-ChildItem $libs -Recurse -Filter 'pyproject.toml' -ErrorAction SilentlyContinue |
                Sort-Object FullName | ForEach-Object { $parts += (Get-Content $_.FullName -Raw) }
        }
        $joined = [string]::Join("`n", $parts)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        $bytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($joined))
        return (-join ($bytes | ForEach-Object { $_.ToString('x2') }))
    } catch { return '' }
}

function Test-PythonVenv {
    param(
        [Parameter(Mandatory)][string]$Dir,
        [Parameter(Mandatory)][string]$Python
    )
    if (-not (Test-Path -LiteralPath (Join-Path $Dir 'pyvenv.cfg') -PathType Leaf)) {
        return $false
    }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        return $false
    }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $probe = @(& $Python -c 'import os, sys; print(os.path.normcase(os.path.abspath(sys.prefix))); print("1" if sys.prefix != sys.base_prefix else "0")' 2>$null)
        if ($LASTEXITCODE -ne 0 -or $probe.Count -lt 2 -or "$($probe[1])".Trim() -ne '1') {
            return $false
        }
        $actual = [IO.Path]::GetFullPath("$($probe[0])".Trim()).TrimEnd('\', '/')
        $expected = [IO.Path]::GetFullPath($Dir).TrimEnd('\', '/')
        return [StringComparer]::OrdinalIgnoreCase.Equals($actual, $expected)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

function Invoke-VersionedSlotClean {
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I $vr --root $InstallDir construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $wheelOptions = Get-NativeWheelConstructionOptions -Profile $WheelProfile `
        -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-codespaces' `
        -Uv $WheelUv -HealthModule 'agent_codespaces' -Repair:$Force
    $script:RuntimeConstructionReuse = Start-RuntimeConstruction `
        -Python $py -Helper $vr -Root $InstallDir -Version $SrcVersion `
        -PayloadHash (Get-PayloadHash) -LinkName (Split-Path -Leaf $LinkDir) @wheelOptions
    if ($NativeWheelSelection) {
        Set-NativeWheelRuntimeVersion -Root $InstallDir -Version $script:RuntimeConstructionSession.Version
    }
    Assert-SourceRuntime
    return $true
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

function Get-InstalledPackageDir {
    param([string]$Python, [string]$Module)
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $dir = & $Python -c "import $Module, os; print(os.path.dirname($Module.__file__))" 2>$null
    $ErrorActionPreference = $prevEAP
    if ($dir) { return ($dir | Out-String).Trim() }
    return $null
}

function Stamp-BuildInfo {
    <# Stamp _build_info.py into the INSTALLED site-packages copy (post-install).
       agent-codespaces ships no _build_info.py in source, so this provides the
       version/commit that `agent-codespaces version` reports. #>
    param([string]$Python)
    $pkgDir = Get-InstalledPackageDir -Python $Python -Module 'agent_codespaces'
    if (-not $pkgDir) {
        Write-ServiceWarn "Could not locate installed agent_codespaces -- build info not stamped"
        return
    }
    $ts = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $git = Get-GitInfo -Path $RepoRoot
    $srcNorm = ($PluginDir -replace '\\', '/')
    $ver = '0.0.0'
    $pyproj = Join-Path $PluginDir 'pyproject.toml'
    if (Test-Path $pyproj) {
        $verLine = Select-String -Path $pyproj -Pattern '^\s*version\s*=' | Select-Object -First 1
        if ($verLine) { $ver = ($verLine.Line -replace '.*=\s*"([^"]+)".*','$1') }
    }
    $biContent = @"
`"`"`"Build provenance -- auto-generated at deploy time. Do not edit.`"`"`"

from __future__ import annotations

BUILD_INFO: dict[str, str] = {
    "version": "$ver",
    "commit": "$($git.commit)",
    "branch": "$($git.branch)",
    "build_timestamp": "$ts",
    "source": "$srcNorm",
}
"@
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText((Join-Path $pkgDir '_build_info.py'), $biContent, $utf8NoBom)
}

function Assert-Uv {
    if ($WheelProfile) {
        $script:UvCommand = (Get-Command $WheelUv -CommandType Application -ErrorAction Stop).Source
        return
    }
    $script:UvCommand = Ensure-Uv -InstallRoot $InstallDir
    if (-not $script:UvCommand) {
        throw "uv is required but acquisition failed. Install uv and retry."
    }
}

function Install-PackageInto {
    <# uv pip install the vendored libs (ssh-manager, credential-relay, zdd,
       venue-copilot, session-liveness-probe, single-instance-lease,
       remote-login-shell) then agent-codespaces into the
       given venv python. Non-editable by default;
       deps resolved from pyproject.toml. The vendored libs are force-reinstalled
       so a local code change propagates even without a version bump (uv
       otherwise skips a same-version path dep, leaving the venv stale).

       Development generations use the same non-editable installation recipe
       as numbered releases. #>
    param([string]$Python)
    Assert-SourceRuntime
    if (-not (Test-Path (Join-Path $SshMgrDir 'pyproject.toml'))) {
        Write-ServiceErr "ssh-manager source not found at $SshMgrDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $CredRelayDir 'pyproject.toml'))) {
        Write-ServiceErr "credential-relay source not found at $CredRelayDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $CfgMigrateDir 'pyproject.toml'))) {
        Write-ServiceErr "config-migrate source not found at $CfgMigrateDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $ZddDir 'pyproject.toml'))) {
        Write-ServiceErr "zdd source not found at $ZddDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $VenueCopilotDir 'pyproject.toml'))) {
        Write-ServiceErr "venue-copilot source not found at $VenueCopilotDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $SessionLivenessProbeDir 'pyproject.toml'))) {
        Write-ServiceErr "session-liveness-probe source not found at $SessionLivenessProbeDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $SingleInstanceLeaseDir 'pyproject.toml'))) {
        Write-ServiceErr "single-instance-lease source not found at $SingleInstanceLeaseDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $RemoteLoginShellDir 'pyproject.toml'))) {
        Write-ServiceErr "remote-login-shell source not found at $RemoteLoginShellDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $UpdateDriverDir 'pyproject.toml'))) {
        Write-ServiceErr "update-driver source not found at $UpdateDriverDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $ProcessTelemetryDir 'pyproject.toml'))) {
        Write-ServiceErr "process-telemetry source not found at $ProcessTelemetryDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $CliCoreDir 'pyproject.toml'))) {
        Write-ServiceErr "cli-core source not found at $CliCoreDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $KillswitchDir 'pyproject.toml'))) {
        Write-ServiceErr "killswitch source not found at $KillswitchDir"
        return $false
    }
    # Pre-strip: rename any locked console-script trampoline aside so uv can write
    # a fresh one (Windows denies overwriting an in-use .exe -- os error 5; the
    # stale binstub or a live `agent-codespaces ssh` session may hold it open).
    Remove-ConsoleTrampolines -VenvDir (Split-Path -Parent (Split-Path -Parent $Python))
    $sources = [ordered]@{
        'agent-ssh-manager' = $SshMgrDir
        'agent-credential-relay' = $CredRelayDir
        'agent-config-migrate' = $CfgMigrateDir
        'agent-zdd' = $ZddDir
        'agent-venue-copilot' = $VenueCopilotDir
        'agent-session-liveness-probe' = $SessionLivenessProbeDir
        'agent-single-instance-lease' = $SingleInstanceLeaseDir
        'agent-remote-login-shell' = $RemoteLoginShellDir
        'agent-update-driver' = $UpdateDriverDir
        'agent-process-telemetry' = $ProcessTelemetryDir
        'agent-cli-core' = $CliCoreDir
        'agent-killswitch' = $KillswitchDir
        'agent-codespaces' = $PluginDir
    }
    $installArguments = @('--python', $Python)
    foreach ($entry in $sources.GetEnumerator()) {
        $installArguments += @('--reinstall-package', $entry.Key, $entry.Value)
    }
    $result = Invoke-UvPipInstallResilient -UvCommand $UvCommand `
        -Arguments ($installArguments + @('--quiet'))
    if ($result.ExitCode -ne 0) {
        Write-ServiceErr "agent-codespaces closure install failed (exit $($result.ExitCode)): $($result.Output)"
        return $false
    }
    # Strip the uv-regenerated console-script trampoline(s) (SAC-blocked, unused).
    Remove-ConsoleTrampolines -VenvDir (Split-Path -Parent (Split-Path -Parent $Python))
    return $true
}

function Deploy-Package {
    Assert-SourceRuntime
    <# Install agent-codespaces into its own venv and stamp build info. #>
    if ($script:RuntimeConstructionReuse) { return $true }
    if (-not (Install-PackageInto -Python $VenvPython)) { return $false }
    Stamp-BuildInfo -Python $VenvPython
    Write-ServiceOk "Package installed into venv"

    # #1643: agent-codespaces is a PURE providers.d marker -- the bridge daemon
    # drives our binstub over a process boundary and NEVER imports agent_codespaces.
    # So we install ONLY into our own venv and drop the providers.d marker (via
    # register-bridge-provider.ps1); we deliberately do NOT vendor a copy into the
    # agent-bridge venv (the retired issue-#14 sync). agent-bridge's own installer
    # prunes any stale copy and guards against one lingering.
    return $true
}

# === mutable-dev-slot (#3376/Phase 2) ===
function Deploy-VersionedRuntimeHelper {
    <# Copy versioned_runtime.py into the plugin's own root (sibling of
       versions/), so the DEPLOYED agent-codespaces CLI's `dev-release`/
       `dev-status` verbs can shell out to it even when the operator is not
       standing in a source checkout (docs/patterns/mutable-dev-slot.md
       Runtime accessibility). Publication must not leave a stale release helper. #>
    if (-not $VersionedRuntime) { return }
    foreach ($name in @('versioned_runtime_leases.py', 'versioned_runtime_construction.py', 'versioned_runtime_source.py', 'versioned_runtime_publication.py', 'versioned_runtime.py')) {
        $destination = Join-Path $InstallDir $name
        $temporary = "$destination.tmp-$([guid]::NewGuid().ToString('N'))"
        try {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) `
                -Destination $temporary -ErrorAction Stop
            if (Test-Path -LiteralPath $destination) {
                [IO.File]::Replace($temporary, $destination, [NullString]::Value)
            } else {
                [IO.File]::Move($temporary, $destination)
            }
        } finally {
            if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force -ErrorAction Stop }
        }
    }
}

function Resolve-DevSlotOwner {
    <# The absolute worktree checkout path claiming/releasing development
       generations -- the same value + resolution `agent-codespaces`' own
       cross-machine CodeSpace claims already use as their `owner`
       (docs/patterns/mutable-dev-slot.md). Falls back to this repo checkout's
       own root when `agent-worktrees` is unavailable (e.g. a bare clone). #>
    if (Get-Command 'agent-worktrees' -ErrorAction SilentlyContinue) {
        $prevEAP = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        $out = (& agent-worktrees get worktree-dir 2>$null | Out-String).Trim()
        $ErrorActionPreference = $prevEAP
        if ($LASTEXITCODE -eq 0 -and $out) { return $out }
    }
    return $RepoRoot
}

function Invoke-Dev {
    <# Every source refresh builds a separate non-editable generation. #>
    Write-Step 'agent-codespaces dev; explicitly claimed runtime'
    if (-not $VersionedRuntime) {
        Write-ServiceErr 'dev mode requires the versioned-runtime layout (no version in pyproject.toml?)'
        return $false
    }
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    $owner = Resolve-DevSlotOwner
    $devVersion = 'dev-' + [guid]::NewGuid().ToString('N')
    $devDir = Join-Path (Join-Path $InstallDir 'versions') $devVersion
    $devPython = Join-Path $devDir 'Scripts\python.exe'

    Assert-Uv
    $prevVersionResult = Invoke-VersionedRuntime -Arguments @('--root', $InstallDir, '--link-name', '.venv', 'current')
    $prevVersion = $prevVersionResult.Output

    $claimArgs = @('--root', $InstallDir, 'dev-claim', '--owner', $owner)
    if ($prevVersion) { $claimArgs += @('--previous-version', $prevVersion) }
    if ($Force) { $claimArgs += '--force' }
    $claim = Invoke-VersionedRuntime -Arguments $claimArgs
    if ($claim.ExitCode -eq 2) {
        Write-ServiceErr "dev slot is already claimed by a different owner: $($claim.Output)"
        Write-ServiceErr "Pass -Force to override, or release it from its current owner first."
        return $false
    } elseif ($claim.ExitCode -ne 0) {
        Write-ServiceErr "dev-claim failed: $($claim.Output)"
        return $false
    }
    $restoreNote = if ($prevVersion) { " (restores to '$prevVersion' on release)" } else { '' }
    Write-ServiceOk "dev slot claimed by ${owner}${restoreNote}"

    $py = Get-BootstrapPython
    if (-not $py) { throw 'Development construction requires a bootstrap interpreter' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I $vr --root $InstallDir construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical development construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $payloadHash = Get-PayloadHash
    [void](Start-RuntimeConstruction -Python $py -Helper $vr -Root $InstallDir `
        -Version $devVersion -PayloadHash $payloadHash -LinkName '.venv' -DevOwner $owner)
    try {
    if (-not (New-CodespacesApplicationVenv -Directory $devDir -Python $devPython)) {
        Write-ServiceErr "Development venv creation failed at ${devDir}"
        return $false
    }

    if (-not (Install-PackageInto -Python $devPython)) { return $false }

    if (-not (Test-CodespacesRuntime -Python $devPython)) {
        Write-ServiceErr 'dev slot failed its module launch health gate -- not activating'
        return $false
    }

    if ((Get-PayloadHash) -ne $payloadHash) { throw 'Development payload changed during construction' }
    Complete-RuntimeConstruction -PayloadHash $payloadHash
    Deploy-VersionedRuntimeHelper
    if (-not (Test-Path (Join-Path $InstallDir 'versioned_runtime.py'))) {
        throw 'Development release helper was not staged'
    }
    $act = Invoke-VersionedRuntime -Arguments @('--root', $InstallDir, '--link-name', '.venv', 'activate', $devVersion, '--no-link', '--dev-owner', $owner)
    if ($act.ExitCode -ne 0) {
        Write-ServiceErr "Failed to activate dev slot: $($act.Output)"
        return $false
    }
    Write-ServiceOk "Development generation active: $devVersion (copied source: $PluginDir)"

    Deploy-SelfProvisioningBinstub
    Write-Host ''
    Write-ServiceOk "$ServiceName dev slot ready. Edit $PluginDir and re-run 'dev' to refresh."
    Write-ServiceOk "Release when done: agent-codespaces dev-release"
    return $true
    } finally {
        Stop-RuntimeConstruction
    }
}
# === end mutable-dev-slot ===

function Select-InstallRuntimeGeneration {
    Assert-SourceRuntime
    $py = Get-BootstrapPython
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    $nativeError = ''
    $selectionArguments = @(
        '-I', '-B', (Join-Path $ScriptDir 'runtime-generation.py'), '--root', $InstallDir,
        '--version', $SourceVersion, '--payload-hash', (Get-PayloadHash), '--require-retained-helpers'
    )
    if ($script:SourceRuntimeIdentity) {
        $selectionArguments += @('--source-identity', $script:SourceRuntimeIdentity)
    }
    $candidate = Invoke-Hidden -FilePath $py -ArgList $selectionArguments -ErrorOutput ([ref]$nativeError)
    if ($LASTEXITCODE -ne 0) { throw "Runtime generation selection failed: $candidate$nativeError" }
    $script:SrcVersion = $candidate.Trim()
    $script:VenvDir = Join-Path (Join-Path $InstallDir 'versions') $SrcVersion
    $script:VenvPython = if ([IO.Path]::DirectorySeparatorChar -eq '\') {
        Join-Path $VenvDir 'Scripts\python.exe'
    } else { Join-Path $VenvDir 'bin/python' }
    $script:LinkDir = $VenvDir
    $script:LinkPython = $VenvPython
}

function New-CodespacesApplicationVenv {
    param([Parameter(Mandatory)][string]$Directory, [Parameter(Mandatory)][string]$Python)
    $support = Get-CodespacesInstallerSupport
    . (Join-Path $support 'bootstrap-uv.ps1')
    $environment = Get-UvBootstrapEnvironment
    $environment.UV_CONFIG_FILE = $null
    $environment.UV_NO_CONFIG = '1'
    $previous = @{}
    try {
        foreach ($name in $environment.Keys) {
            $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            if ($null -eq $environment[$name]) {
                Remove-Item -LiteralPath "Env:\$name" -ErrorAction SilentlyContinue
            } else {
                [Environment]::SetEnvironmentVariable($name, $environment[$name], 'Process')
            }
        }
        return (New-SignedVenv -VenvDir $Directory -VenvPython $Python -UvCommand $UvCommand `
            -PythonVersion '3.12' -MinimumSignedBaseVersion ([version]'3.11') -WithoutPip)
    } finally {
        foreach ($name in $previous.Keys) {
            if ($null -eq $previous[$name]) {
                Remove-Item -LiteralPath "Env:\$name" -ErrorAction SilentlyContinue
            } else {
                [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
            }
        }
    }
}

function Deploy-Venv {
    Assert-SourceRuntime
    <# Create the Python venv via uv. Deps come from pyproject at package
       install time -- no ad-hoc pyyaml here. #>
    if ((Test-Path -LiteralPath (Join-Path $VenvDir '.install-complete.json')) -and
        -not (Test-CodespacesRuntime -Python $VenvPython)) {
        Write-ServiceErr "Completed runtime slot failed its module launch health gate (versions/$SrcVersion). Refusing an in-place rebuild; use distinct-generation repair or a new released version."
        return $false
    }
    [void](Invoke-VersionedSlotClean)
    if ($script:RuntimeConstructionReuse) { return $true }
    Assert-Uv
    if (-not (New-CodespacesApplicationVenv -Directory $VenvDir -Python $VenvPython) -or
        -not (Test-PythonVenv -Dir $VenvDir -Python $VenvPython)) {
        Write-ServiceErr "Venv validation failed at $VenvDir"
        return $false
    }
    Write-ServiceOk "Venv ready at $VenvDir"
    return $true
}

function Deploy-SelfProvisioningBinstub {
    param([string]$SnapshotSourcePath)
    <# Deploy the agent-codespaces CLI binstubs into ~/.local/bin, SELF-PROVISIONING
       (#1393): fast-path the built versioned slot's python; if no slot is built
       yet (a `stamp` deferred the venv), provision on first use by running the
       slot-local snapshot's `scripts/install.ps1 provision`, then dispatch. Opt
       out with AGENT_CODESPACES_NO_SELFPROVISION=1.

       Primary agent-codespaces.ps1 + agent-codespaces.cmd fallback. PowerShell
       resolves a .ps1 (ExternalScript) ahead of a .cmd (Application) in the
       same dir and forwards argv verbatim via @args, so quoting, &&, |, ;, and
       ! in `ssh --remote-cmd` payloads survive intact. A .cmd forwarding %*
       re-tokenizes the command line and mangles (and can inject) those; the
       .cmd is kept only as a fallback for non-PowerShell callers (cmd.exe or a
       bare CreateProcess/PATHEXT spawn). Both launch the module with the signed
       venv python, never the SAC-blocked console-script trampoline .exe. #>
    foreach ($resolver in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $resolver) -PathType Leaf)) {
            throw "Required Codespaces runtime helper is unavailable: $resolver"
        }
    }
    if ($SnapshotSourcePath) {
        $sourcePayload = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
            $env:COPILOT_PLUGIN_STAGED_FROM
        } else { $PluginDir }
        $sourceProject = if ($env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT) {
            $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT
        } else { (Get-Location).ProviderPath }
        Publish-LegacySnapshotSource -SnapshotDir $SnapshotSourcePath -HelperDirectory $PSScriptRoot `
            -PayloadRoot $sourcePayload -PluginId 'agent-codespaces' -RuntimeRoot $InstallDir `
            -ProjectRoot $sourceProject
    }
    foreach ($command in @('agent-codespaces.ps1', 'agent-codespaces.cmd')) {
        if (Test-Path -LiteralPath (Join-Path $LocalBin $command) -PathType Container) {
            throw "Binstub destination must be a file: $command"
        }
    }
    if (-not (Test-Path $LocalBin)) {
        New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $utf8Bom = New-Object System.Text.UTF8Encoding($true)
    $binDir = Join-Path $InstallDir 'bin'
    New-Item -ItemType Directory -Path $binDir -Force -ErrorAction Stop | Out-Null
    foreach ($resolver in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        if (Test-Path -LiteralPath (Join-Path $binDir $resolver) -PathType Container) {
            throw "Runtime helper destination must be a file: $resolver"
        }
    }
    foreach ($resolver in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $resolver) `
            -Destination (Join-Path $binDir $resolver) -Force -ErrorAction Stop
    }

    $ps1Path = Join-Path $LocalBin 'agent-codespaces.ps1'
    $ps1Content = @'
$env:PYTHONUTF8 = '1'
$_root = '__RUNTIME_ROOT__'
$env:AGENT_CODESPACES_HOME = $_root
$resolver = Join-Path $_root 'bin\resolve-runtime.ps1'
if (-not (Test-Path -LiteralPath $resolver -PathType Leaf) -or
    -not (Select-String -LiteralPath $resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
    [Console]::Error.WriteLine('[agent-codespaces] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
function _resolve_cs_py([string]$TraceMode = 'ready') {
    $env:AGENT_RT_ROOT = $_root
    $AgentRtPy = $null
    . $resolver -TraceMode $TraceMode
    if ($AgentRtPy -and $env:AGENT_RT_ROOT) {
        $env:AGENT_CODESPACES_HOME = $env:AGENT_RT_ROOT
    }
    return $AgentRtPy
}
function _run_cs_runtime([string]$Python, [string[]]$Arguments) {
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($PSVersionTable.PSVersion -lt [version]'7.3' -or
            (Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue) -eq 'Legacy') {
            # Legacy native argument passing retokenizes embedded quotes.
            $json = ConvertTo-Json -InputObject @($Arguments) -Compress
            $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
            $bootstrap = "import base64,json,runpy,sys;sys.argv=['agent_codespaces']+json.loads(base64.b64decode(sys.argv[1]));runpy.run_module('agent_codespaces',run_name='__main__',alter_sys=True)"
            & $Python -c $bootstrap $encoded
        } else {
            & $Python -m agent_codespaces @Arguments
        }
    } finally {
        $ErrorActionPreference = $previousEap
    }
    exit $LASTEXITCODE
}
$_py = _resolve_cs_py
if ($_py) { _run_cs_runtime -Python $_py -Arguments $args }
if ($env:AGENT_CODESPACES_NO_SELFPROVISION) { [Console]::Error.WriteLine('[agent-codespaces] runtime not provisioned (AGENT_CODESPACES_NO_SELFPROVISION set).'); exit 1 }
$_snap = ''
try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_inst = if ($_snap) { Join-Path $_snap 'scripts\install.ps1' } else { '' }
if (-not ($_inst -and (Test-Path -LiteralPath $_inst))) { [Console]::Error.WriteLine('[agent-codespaces] cannot self-provision: snapshot installer not found. Re-enable the plugin, then retry.'); exit 127 }
$_probe = Join-Path $_snap 'scripts\installation-context\plugin-publication-probe.ps1'
if (-not (Test-Path -LiteralPath $_probe -PathType Leaf)) {
    [Console]::Error.WriteLine('[agent-codespaces] Runtime publication refused: snapshot admission helper is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
$global:LASTEXITCODE = 0
& $_probe -PayloadRoot $_snap -PluginId 'agent-codespaces' -LegacyRoot $_root
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$_py = _resolve_cs_py normal
if ($_py) { _run_cs_runtime -Python $_py -Arguments $args }
[Console]::Error.WriteLine('[agent-codespaces] runtime not provisioned -- provisioning on first use (acquires uv + builds a venv; ~30-120s). Do not kill; extend your timeout.')
[Console]::Error.WriteLine('::agent-provisioning:: plugin=agent-codespaces eta_seconds=120 reason=first-use')
$_pwsh = Get-Command pwsh -ErrorAction SilentlyContinue
$_exe = if ($_pwsh) { $_pwsh.Source } else { 'powershell.exe' }
$mutex = [System.Threading.Mutex]::new($false, 'Local\Copilot.AgentCodespaces.Provision')
$held = $false
$_provisionRc = 0
try {
    try { $held = $mutex.WaitOne() } catch [System.Threading.AbandonedMutexException] { $held = $true }
    $_py = _resolve_cs_py
    if (-not $_py) {
        $previousEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $_exe -NoProfile -ExecutionPolicy Bypass -File $_inst provision -InstallDir $_root 2>&1 |
                ForEach-Object { [Console]::Error.WriteLine($_) }
        } finally {
            $ErrorActionPreference = $previousEap
        }
        $_provisionRc = $LASTEXITCODE
    }
} finally {
    if ($held) { try { $mutex.ReleaseMutex() } catch {} }
    $mutex.Dispose()
}
if ($_provisionRc -ne 0) {
    [Console]::Error.WriteLine("[agent-codespaces] provisioning failed (exit $_provisionRc).")
    exit $_provisionRc
}
$_py = _resolve_cs_py
if ($_py) { _run_cs_runtime -Python $_py -Arguments $args }
[Console]::Error.WriteLine('[agent-codespaces] provisioning did not yield a runtime. See the log above; retry, or run the snapshot installer manually.')
exit 1
'@
    $ps1Content = $ps1Content.Replace('__RUNTIME_ROOT__', $InstallDir.Replace("'", "''"))
    $temporary = "$ps1Path.$([guid]::NewGuid().ToString('N'))"
    try {
        [IO.File]::WriteAllText($temporary, $ps1Content, $utf8Bom)
        if ([IO.File]::Exists($ps1Path)) {
            [IO.File]::Replace($temporary, $ps1Path, [NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $ps1Path)
        }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }

    $stubPath = Join-Path $LocalBin 'agent-codespaces.cmd'
    $stubContent = @'
@echo off
setlocal
set "PYTHONUTF8=1"
where pwsh >nul 2>&1
if %ERRORLEVEL%==0 (
  pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0agent-codespaces.ps1" %*
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0agent-codespaces.ps1" %*
)
exit /b %ERRORLEVEL%
'@
    $temporary = "$stubPath.$([guid]::NewGuid().ToString('N'))"
    try {
        [IO.File]::WriteAllText($temporary, $stubContent, $utf8NoBom)
        if ([IO.File]::Exists($stubPath)) {
            [IO.File]::Replace($temporary, $stubPath, [NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $stubPath)
        }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
    Write-ServiceOk "Binstub: $ps1Path (+ .cmd fallback, self-provisioning)"

    # Ensure ~/.local/bin is on User PATH
    $currentUserPath = Get-CopilotPersistentEnvironmentVariable -Name 'PATH' -Target 'User'
    if (-not ($currentUserPath -split ';' | Where-Object { $_ -eq $LocalBin })) {
        Set-CopilotPersistentEnvironmentVariable -Name 'PATH' -Value "$LocalBin;$currentUserPath" -Target 'User'
        $env:PATH = "$LocalBin;$env:PATH"
        Write-ServiceChanged "Added $LocalBin to User PATH"
    }
}

function Write-CodespacesDeployManifest {
    if (-not $script:SourceRuntimeIdentity) { Assert-SourceRuntime }
    $fields = @{}
    if ($script:SourceRuntimeIdentity) {
        $data = $script:SourceRuntimeIdentity | ConvertFrom-Json
        foreach ($property in $data.PSObject.Properties) { $fields[$property.Name] = $property.Value }
    }
    $fields['runtime_version'] = $SrcVersion
    Write-DeployManifest -Service 'agent-codespaces' -Plugin 'agent-codespaces' `
        -InstallPath $InstallDir -PluginPath $PluginDir -VenvPath $LinkDir `
        -GetSourceKind { param($path) Get-SourceKind -PluginPath $path } `
        -GetGitInfo {
            param($path)
            if ($script:SourceRuntimeIdentity) { $script:SourceManifestGit }
            else { Get-GitInfo -Path $RepoRoot }
        } `
        -VersionOverride $PackageVersion -AdditionalFields $fields `
        -PayloadHash $(if ($script:SourceRuntimeIdentity) { $script:SourceManifestHash } else { '' })
}

# -- Actions ---------------------------------------------------------------

# -- Connection Owner service (capability-gated, on-demand) ---------------
# Login scheduling is opt-in, separate from connection_owner capability.
# Tenants also start the daemon on demand; idle_shutdown_after owns idle exit.
# Task-only retirement never shuts down an Owner or changes durable state.
function Publish-RuntimeHelperFile {
    [CmdletBinding(DefaultParameterSetName='Source')]
    param(
        [Parameter(Mandatory, Position=0, ParameterSetName='Source')][string]$Source,
        [Parameter(Mandatory, ParameterSetName='Content')][string]$Content,
        [Parameter(Mandatory, Position=1)][string]$Destination
    )
    $invalid = [IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint
    if ($PSCmdlet.ParameterSetName -eq 'Source' -and
        ([IO.File]::GetAttributes($Source) -band $invalid) -ne 0) {
        throw "Runtime helper source must be an ordinary file: $Source"
    }
    if (Test-Path -LiteralPath $Destination) {
        if (([IO.File]::GetAttributes($Destination) -band $invalid) -ne 0) {
            throw "Runtime helper destination must be an ordinary file: $Destination"
        }
        if ($PSCmdlet.ParameterSetName -eq 'Content' -and
            [IO.File]::ReadAllText($Destination) -ceq $Content) { return }
        if ($PSCmdlet.ParameterSetName -eq 'Source' -and
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($Destination)) -ceq
                [Convert]::ToBase64String([IO.File]::ReadAllBytes($Source))) { return }
    }
    $temporary = Join-Path (Split-Path -Parent $Destination) (
        '.' + (Split-Path -Leaf $Destination) + '.' + [Guid]::NewGuid().ToString('N'))
    $created = $false
    try {
        if ($PSCmdlet.ParameterSetName -eq 'Source') {
            [IO.File]::Copy($Source, $temporary, $false)
            $created = $true
        } else {
            $stream = [IO.File]::Open($temporary, [IO.FileMode]::CreateNew,
                [IO.FileAccess]::Write, [IO.FileShare]::None)
            $created = $true
            try {
                $bytes = [Text.UTF8Encoding]::new($true).GetPreamble() +
                    [Text.UTF8Encoding]::new($true).GetBytes($Content)
                $stream.Write($bytes, 0, $bytes.Length)
            } finally { $stream.Dispose() }
        }
        if (Test-Path -LiteralPath $Destination) {
            if (([IO.File]::GetAttributes($Destination) -band $invalid) -ne 0) {
                throw "Runtime helper destination must be an ordinary file: $Destination"
            }
            [IO.File]::Replace($temporary, $Destination, [NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $Destination)
        }
    } finally {
        if ($created -and [IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Publish-ConnectionOwnerEntry {
    $uv = if ($WheelProfile) { $WheelUv } else {
        @(Get-Command uv -CommandType Application -ErrorAction Stop)[0].Source
    }
    if (-not [IO.Path]::IsPathRooted($uv) -or -not [IO.File]::Exists($uv) -or
        $uv -match '[\r\n\x00]' -or $uv -match '[\\/]WindowsApps[\\/]') {
        throw 'Codespaces owner publication requires the prepared uv application.'
    }
    $binDir = Join-Path $InstallDir 'bin'
    New-Item -ItemType Directory -Path $binDir -Force -ErrorAction Stop | Out-Null
    foreach ($helper in @('resolve-runtime.ps1', 'bootstrap-uv.ps1', 'bootstrap-capture.ps1', 'bootstrap-capture.exe')) {
        Publish-RuntimeHelperFile -Source (Join-Path $PSScriptRoot $helper) `
            -Destination (Join-Path $binDir $helper)
    }
    $source = Join-Path $PSScriptRoot 'codespaces-owner.ps1'
    if (([IO.File]::GetAttributes($source) -band
        ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) -ne 0) {
        throw 'Codespaces owner entry source must be an ordinary file.'
    }
    $content = [IO.File]::ReadAllText($source).Replace('__PREPARED_UV__', $uv.Replace("'", "''"))
    Publish-RuntimeHelperFile -Content $content -Destination (Join-Path $binDir 'codespaces-owner.ps1')
}

function Get-ConnectionOwnerConfig {
    <# Ask the freshly-built runtime whether the Connection Owner is enabled.
       Returns @{ Known = <bool>; Enabled = <bool>; Interval = <double> }. A
       query failure is UNKNOWN: do not create a login service or start an
       owner. Capability disablement never authorizes registration removal. #>
    $result = @{ Known = $false; Enabled = $false; Interval = 15.0 }
    $prevEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try {
        $env:PYTHONUTF8 = '1'
        $json = & (Join-Path $InstallDir 'bin\codespaces-owner.ps1') owner --status 2>$null
        if ($LASTEXITCODE -eq 0 -and $json) {
            $obj = (($json | Out-String).Trim() | ConvertFrom-Json)
            # Known only for an object with a real boolean ``enabled`` (and a
            # convertible interval): ``{}``, ``null`` or a truncated payload stays
            # unknown, so it can never unregister an existing Owner task.
            if ($obj -is [psobject] -and $obj.PSObject.Properties['enabled'] -and $obj.enabled -is [bool]) {
                $interval = $result.Interval
                if ($obj.reconcile_interval) { $interval = [double]$obj.reconcile_interval }
                $result.Enabled = $obj.enabled
                $result.Interval = $interval
                $result.Known = $true
            }
        }
    } catch { }
    $ErrorActionPreference = $prevEAP
    return $result
}

function Sync-ConnectionOwnerService {
    <# Register future login starts and independently ensure the selected runtime.
       Updating a task does not start a new instance while IgnoreNew holds V1.
       No predecessor shutdown is a prerequisite for installation or startup. #>
    $policy = Get-WindowsScheduledTaskPolicy
    if ($policy -eq 'absent') {
        Remove-OwnerScheduledTaskOnly
    } elseif ($policy -eq 'preserve') {
        if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {
            Write-ServiceOk 'Windows scheduling preserved; task module unavailable, installer owner startup deferred to on-demand use'
            return
        }
        $task = Get-OwnerScheduledTask
        if ($task -and ($task.State -eq 'Disabled' -or -not $task.Settings.Enabled)) {
            Write-ServiceOk 'Connection Owner scheduled task disabled; installer startup held'
            return
        }
    } else {
        $task = Get-OwnerScheduledTask
        if ($task) { Assert-OwnerScheduledTaskOwned $task }
    }
    Publish-ConnectionOwnerEntry
    $co = Get-ConnectionOwnerConfig
    if (-not $co.Known) {
        throw 'Connection Owner config query failed; selected Owner readiness not confirmed'
    }
    if (-not $co.Enabled) {
        Write-ServiceOk 'Connection Owner disabled -- not starting an owner'
        return
    }
    $stub = Join-Path $InstallDir 'bin\codespaces-owner.ps1'
    if ($policy -eq 'preserve') {
        Write-ServiceOk 'Windows scheduling preserved; no task created or rewritten'
    } elseif ($policy -eq 'absent') {
        Write-ServiceOk 'Windows login task absent; reconciling selected Connection Owner independently'
    } elseif (-not (Test-Path $stub)) {
        Write-ServiceWarn "Connection Owner enabled but binstub missing ($stub) -- skipping service provisioning"
    } else {
      try {
        $pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
        $exe = if ($pwshCmd) { $pwshCmd.Source } else { (Get-Command powershell.exe).Source }
        # conhost --headless so Windows Terminal / the DefTerm handoff can't surface
        # this at-logon task's pwsh as a visible console window -- -WindowStyle Hidden
        # alone is ignored by DefTerm (windows-launch-hardening #786; matches the
        # agent-bridge / agent-dispatch scheduled-task pattern).
        $action = New-ScheduledTaskAction -Execute 'conhost.exe' `
            -Argument "--headless `"$exe`" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$stub`" owner" `
            -WorkingDirectory $InstallDir
        # Optional per-machine S4U logon policy (~/.copilot-extensions/windows-task-policy.json).
        $csPolicyPath = if ($env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY) {
            $env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY.Trim()
        } elseif ($env:USERPROFILE) {
            Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'windows-task-policy.json'
        } else { '' }
        $csLogonType = 'Interactive'
        if ($csPolicyPath -and (Test-Path -LiteralPath $csPolicyPath)) {
            $cpItem = Get-Item -LiteralPath $csPolicyPath -Force -ErrorAction Stop
            if ($cpItem.PSIsContainer -or ($cpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $cpItem.Length -gt 16384) {
                throw 'Windows task policy must be a bounded ordinary file'
            }
            $cpDoc = [IO.File]::ReadAllText($cpItem.FullName) | ConvertFrom-Json -ErrorAction Stop
            if ($cpDoc.schema -cne 'copilot-extensions.windows-task-policy' -or
                $cpDoc.version -ne 1 -or
                ($cpDoc.version -isnot [int] -and $cpDoc.version -isnot [long])) {
                throw 'Unsupported windows-task-policy document'
            }
            $cpVal = ([string]$cpDoc.logon_type).Trim().ToLowerInvariant()
            if ($cpVal -ceq 's4u') { $csLogonType = 'S4U' }
            elseif ($cpVal -ceq 'interactive') { $csLogonType = 'Interactive' }
            else { throw "Unsupported windows-task-policy logon_type: $($cpDoc.logon_type)" }
        }
        if ($csLogonType -ceq 'S4U') {
            $trigger = @(
                (New-ScheduledTaskTrigger -AtStartup),
                (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)
            )
            $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME `
                -LogonType S4U -RunLevel Limited
        } else {
            # Interactive at-logon: default when no S4U opt-in is configured.
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
            $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME `
                -LogonType Interactive -RunLevel Limited
        }
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
            -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        # Idempotent no-op when nothing changed (mirrors agent-vault/agent-index/
        # agent-dispatch): the task's action points at a stable binstub
        # ($stub) plus a stable host binary ($exe, resolved above the same way
        # those plugins do), so it is byte-identical across routine updates and
        # never needs a rewrite. Registering it again via `-Force` regardless
        # requires the same elevation as any other Task Scheduler write, so a
        # routine, nothing-changed update would otherwise fail with the same
        # Access-Denied WARN every single run on a non-elevated host.
        $existingTask = $task
        $existingAction = if ($existingTask) { @($existingTask.Actions) | Select-Object -First 1 } else { $null }
        $existingLogon = if ($existingTask -and $existingTask.Principal) { "$($existingTask.Principal.LogonType)" } else { '' }
        $logonCurrent = (-not $existingLogon) -or ($existingLogon -eq $csLogonType)
        $actionCurrent = $existingAction -and
            $existingAction.Execute -eq $action.Execute -and
            ("$($existingAction.Arguments)").Trim() -eq ("$($action.Arguments)").Trim() -and
            $logonCurrent
        if ($actionCurrent) {
            Write-ServiceOk "Connection Owner scheduled task already correct ($OwnerTaskName) -- left registered as-is"
        } else {
            Register-ScheduledTask -TaskName $OwnerTaskName -Action $action -Trigger $trigger `
                -Principal $principal -Settings $settings -Force -ErrorAction Stop | Out-Null
            Write-ServiceChanged "Registered Connection Owner scheduled task ($OwnerTaskName; interval=$($co.Interval)s)"
        }
      } catch {
        Write-ServiceWarn "Connection Owner service provisioning failed: $_"
      }
    }
    # The selected Python uses the existing owned/headless daemon launch API.
    # Readiness is this build's own beacon, possibly passive while V1 drains;
    # never await an old task, require its IPC contract, or stop it here.
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $stub -EnsureSelected
        if ($LASTEXITCODE -eq 0) {
            Write-ServiceOk 'Selected Connection Owner started (work activation may still be draining)'
        } else {
            Write-ServiceWarn 'Selected Connection Owner startup not confirmed; code installation is retained'
        }
    } finally {
        $ErrorActionPreference = $previousEap
    }
}

function Invoke-Install {
    param([switch]$RuntimeOnly)
    if ($RuntimeOnly) {
        Write-Step 'agent-codespaces provision'
    } else {
        Write-Step 'agent-codespaces install'
    }
    # Create directories
    $directories = @($InstallDir)
    if (-not $RuntimeOnly) { $directories += $LocalBin }
    foreach ($dir in $directories) {
        if (-not (Test-Path $dir)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
        }
    }

    Select-InstallRuntimeGeneration
    # Deploy venv
    if (-not (Deploy-Venv)) { throw 'Venv deployment failed' }

    # Deploy package
    if (-not (Deploy-Package)) { throw 'Package deployment failed' }

    # Versioned layout (#581): health-gate the slot + swap the `.venv` link.
    if (-not (Invoke-VersionedActivate)) { throw 'Runtime activation failed' }

    # Stage versioned_runtime.py at the root so the deployed CLI's
    # dev-release/dev-status verbs work without a source checkout (#3376).
    Deploy-VersionedRuntimeHelper

    # Deploy binstub
    if (-not $RuntimeOnly) { Deploy-SelfProvisioningBinstub }

    # Machine-local config schema migration (idempotent + atomic; never touches
    # repo-committed .agent-codespaces/config.yaml -- that is an adopt concern). Non-fatal.
    try {
        $env:PYTHONUTF8 = '1'
        & $VenvPython -m agent_codespaces config-migrate 2>&1 | ForEach-Object { Write-Host "  $_" }
    } catch {
        Write-ServiceWarn "Config migration skipped: $_"
    }

    # Write manifest
    Write-CodespacesDeployManifest

    # Verify the module launch from the venv. Retry briefly
    # for transient AV file locks.
    $launchOk = $false
    for ($i = 0; $i -lt 3; $i++) {
        if (Test-CodespacesRuntime -Python $LinkPython) { $launchOk = $true; break }
        Start-Sleep -Seconds 1
    }
    if ($launchOk) {
        Write-ServiceOk 'Verification: module launches successfully'
    } else {
        Write-ServiceErr 'Verification: module launch failed'
        throw 'Runtime verification failed'
    }

    # Connection Owner daemon (config-gated; default on unless opted out).
    Sync-ConnectionOwnerService

    Write-Host ''
    Write-ServiceOk "$ServiceName installed"
}

function Invoke-Uninstall {
    Write-ServiceHeader "$ServiceName Uninstall"
    if ($DryRun) { Write-Host '(dry run -- nothing will be changed)' -ForegroundColor Yellow }

    . (Join-Path $PSScriptRoot 'uninstall-runtime.ps1')
    Invoke-StatePreservingUninstall -AdmissionOnly
    if (-not $DryRun -and $env:OS -eq 'Windows_NT' -and
        $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1') {
        & $driverPython @driverArguments --remove-broker
        if ($LASTEXITCODE -ne 0) { throw 'Owned runtime broker removal failed; runtimes preserved' }
    }
    Invoke-StatePreservingUninstall -Preview:$DryRun

    # A marketplace invocation self-stages below the runtime tree. Leave that
    # working directory before removing the tree so uninstall never deletes its
    # own active ancestor.
    $cwd = [IO.Directory]::GetCurrentDirectory()
    $installPrefix = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
    if ($cwd.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        if (-not $DryRun) {
            Set-Location -LiteralPath $env:USERPROFILE
            [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
        }
    }

    if (-not $DryRun) { Write-ServiceChanged "Owned runtime removed; durable and unknown state retained: $InstallDir" }

    if ($DryRun) {
        Write-Host "$ServiceName uninstall dry run complete -- nothing was changed" -ForegroundColor Yellow
    } else {
        Write-ServiceOk "$ServiceName uninstalled"
    }
}

function Invoke-Status {
    Write-ServiceHeader "$ServiceName Status"

    # Install dir
    if (Test-Path $InstallDir) {
        Write-ServiceOk "Install dir: $InstallDir"
    } else {
        Write-ServiceErr "Not installed ($InstallDir not found)"
        return
    }

    # Venv
    if (Test-Path $LinkPython) {
        Write-ServiceOk "Venv: $LinkDir"
    } else {
        Write-ServiceErr "Venv missing"
    }

    # Package (installed into the venv)
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $LinkPython -c 'import agent_codespaces' 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-ServiceOk "Package: agent_codespaces importable in venv"
    } else {
        Write-ServiceErr "Package not importable in venv"
    }
    & $VenvPython -c 'import ssh_manager' 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-ServiceOk "ssh-manager: importable in venv"
    } else {
        Write-ServiceErr "ssh-manager not importable in venv"
    }
    & $VenvPython -c 'import credential_relay' 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-ServiceOk "credential-relay: importable in venv"
    } else {
        Write-ServiceErr "credential-relay not importable in venv"
    }
    $ErrorActionPreference = $prevEAP

    # Launch path (SAC-safe model): the Windows console-script exe is
    # deliberately stripped post-install (unsigned PE, blocked by Smart App
    # Control); the binstub, services, and probes all launch via
    # "python.exe -m agent_codespaces". So verify *that* path works rather than
    # the (intentionally absent) Scripts\agent-codespaces.exe -- checking the
    # stripped exe here reported a bogus "Console script missing" error and made
    # a healthy deploy look broken (#49).
    if (Test-CodespacesRuntime -Python $VenvPython) {
        Write-ServiceOk "Launch path: python -m agent_codespaces"
    } else {
        Write-ServiceErr "Launch path failed: python -m agent_codespaces"
    }

    # Binstub
    $ps1Path = Join-Path $LocalBin 'agent-codespaces.ps1'
    $cmdPath = Join-Path $LocalBin 'agent-codespaces.cmd'
    if (Test-Path $ps1Path) {
        $suffix = if (Test-Path $cmdPath) { ' (+ .cmd fallback)' } else { '' }
        Write-ServiceOk "Binstub: $ps1Path$suffix"
    } elseif (Test-Path $cmdPath) {
        Write-ServiceWarn "Only .cmd fallback present: $cmdPath (no .ps1 -- args may mangle in PowerShell)"
    } else {
        Write-ServiceWarn "Binstub not found at $ps1Path"
    }

    # Version (from the installed package, via the SAC-safe launch path)
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $verInfo = & $VenvPython -m agent_codespaces version 2>$null
    $ErrorActionPreference = $prevEAP
    if ($verInfo) {
        Write-ServiceOk "Version: $(($verInfo | Out-String).Trim())"
    }

    # Deploy manifest + source footprint (local checkout vs marketplace)
    $manifest = Join-Path $InstallDir 'deploy-manifest.json'
    if (Test-Path $manifest) {
        try {
            $m = Get-Content $manifest -Raw | ConvertFrom-Json
            if ($m.source) {
                $extra = ''
                if ($m.source.kind -eq 'local' -and $m.source.commit) {
                    $extra = " @ $($m.source.commit)$(if ($m.source.dirty) { '+dirty' })"
                }
                Write-ServiceOk "Source: $($m.source.kind) ($($m.source.version))$extra"
            }
            Write-ServiceOk "Deployed: $($m.deployed_at)"
        } catch { }
    }

    # gh CLI
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if ($gh) {
        Write-ServiceOk "gh CLI: $($gh.Source)"
    } else {
        Write-ServiceWarn "gh CLI not found"
    }

    # ssh
    $ssh = Get-Command ssh -ErrorAction SilentlyContinue
    if ($ssh) {
        Write-ServiceOk "ssh: $($ssh.Source)"
    } else {
        Write-ServiceWarn "ssh not found"
    }
}

function Invoke-Update {
    Write-Step 'agent-codespaces update'

    if (-not (Test-Path $InstallDir)) {
        Write-ServiceWarn "Not installed -- running full install"
        Invoke-Install
        return
    }

    Select-InstallRuntimeGeneration
    # Re-deploy venv (update deps)
    if (-not (Deploy-Venv)) { throw 'Venv deployment failed' }

    # Re-deploy package
    if (-not (Deploy-Package)) { throw 'Package deployment failed' }

    # Versioned layout (#581): health-gate the slot + swap the `.venv` link.
    if (-not (Invoke-VersionedActivate)) { throw 'Runtime activation failed' }

    # Stage versioned_runtime.py at the root so the deployed CLI's
    # dev-release/dev-status verbs work without a source checkout (#3376).
    Deploy-VersionedRuntimeHelper

    # Re-deploy binstub
    Deploy-SelfProvisioningBinstub

    # Machine-local config schema migration (idempotent + atomic; never touches
    # repo-committed .agent-codespaces/config.yaml -- that is an adopt concern). Non-fatal.
    try {
        $env:PYTHONUTF8 = '1'
        & $VenvPython -m agent_codespaces config-migrate 2>&1 | ForEach-Object { Write-Host "  $_" }
    } catch {
        Write-ServiceWarn "Config migration skipped: $_"
    }

    # Update manifest
    Write-CodespacesDeployManifest

    # Connection Owner daemon (config-gated; default on unless opted out).
    Sync-ConnectionOwnerService

    Write-ServiceOk "$ServiceName updated"
}

function Materialize-SnapshotDependencies {
    param([Parameter(Mandatory)][string]$SnapshotDir, [switch]$PayloadCopied)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $libsDir = Join-Path $SnapshotDir 'libs'
    New-Item -ItemType Directory -Path $libsDir -Force | Out-Null
    $libraries = [ordered]@{
        'agent-repository-policy' = 'repository-policy'
        'agent-configuration-layers' = 'configuration-layers'
        'agent-update-driver' = 'update-driver'
        'agent-process-telemetry' = 'process-telemetry'
        'agent-cli-core' = 'cli-core'
        'agent-killswitch' = 'killswitch'
        'agent-ssh-manager' = 'ssh-manager'
        'agent-credential-relay' = 'credential-relay'
        'agent-config-migrate' = 'config-migrate'
        'agent-plugin-resolve' = 'plugin-resolve'
        'agent-procutil' = 'agent-procutil'
        'agent-dropin-registry' = 'dropin-registry'
        'agent-plugin-activation' = 'plugin-activation'
        'agent-venue-copilot' = 'venue-copilot'
        'agent-zdd' = 'zdd'
        'agent-session-liveness-probe' = 'session-liveness-probe'
        'agent-single-instance-lease' = 'single-instance-lease'
        'agent-remote-login-shell' = 'remote-login-shell'
    }
    $pyproject = Join-Path $SnapshotDir 'pyproject.toml'
    $text = [IO.File]::ReadAllText($pyproject)
    foreach ($entry in $libraries.GetEnumerator()) {
        $source = Join-Path (Join-Path $PluginDir 'libs') $entry.Value
        $payloadLibrary = Test-Path -LiteralPath (Join-Path $source 'pyproject.toml')
        if (-not $payloadLibrary) {
            $source = Join-Path (Join-Path $RepoRoot 'libs') $entry.Value
        }
        if (-not (Test-Path -LiteralPath (Join-Path $source 'pyproject.toml'))) {
            throw "Cannot locate required snapshot library: $($entry.Value)"
        }
        $destination = Join-Path $libsDir $entry.Value
        if (-not ($PayloadCopied -and $payloadLibrary -and
                (Test-Path -LiteralPath (Join-Path $destination 'pyproject.toml')))) {
            if (Test-Path -LiteralPath $destination) {
                Remove-Item -LiteralPath $destination -Recurse -Force -ErrorAction Stop
            }
            Copy-InstallSnapshotItem -Source $source -Destination $destination
        }
        $oldLine = '{0} = {{ path = "../../libs/{1}", editable = true }}' -f $entry.Key, $entry.Value
        $newLine = '{0} = {{ path = "libs/{1}" }}' -f $entry.Key, $entry.Value
        $text = $text.Replace($oldLine, $newLine)
        $nestedProject = Join-Path $destination 'pyproject.toml'
        $nestedText = [IO.File]::ReadAllText($nestedProject).Replace(', editable = true }', ' }')
        [IO.File]::WriteAllText($nestedProject, $nestedText, $utf8NoBom)
    }
    [IO.File]::WriteAllText($pyproject, $text, $utf8NoBom)

    foreach ($ext in @('sh', 'ps1')) {
        $name = "installer-engine.$ext"
        $source = Join-Path $PSScriptRoot $name
        if (-not (Test-Path -LiteralPath $source)) {
            $source = Join-Path (Join-Path $RepoRoot 'libs\installer-engine') $name
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path (Join-Path $SnapshotDir 'scripts') $name) -Force
    }
    $installSh = Join-Path $SnapshotDir 'scripts\install.sh'
    $shText = [IO.File]::ReadAllText($installSh).Replace(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"',
        '. "$SCRIPT_DIR/installer-engine.sh"')
    [IO.File]::WriteAllText($installSh, $shText, $utf8NoBom)
    $installPs1 = Join-Path $SnapshotDir 'scripts\install.ps1'
    $ps1Text = [IO.File]::ReadAllText($installPs1).Replace(
        '. (Join-Path $PSScriptRoot ''..\..\..\libs\installer-engine\installer-engine.ps1'')',
        '. (Join-Path $PSScriptRoot ''installer-engine.ps1'')')
    [IO.File]::WriteAllText($installPs1, $ps1Text, $utf8NoBom)
}

function Invoke-Stamp {
    # Fast base install (#1393, snapshot slot model): copy the payload SOURCE
    # into a per-version snapshot under ~/.agent-codespaces/snapshots/<ver>/,
    # record markers, and deploy the self-provisioning binstub -- deferring the
    # heavy venv build to the binstub's first use. No venv, no uv; fits a
    # sessionStart grace window and NEVER holds the marketplace payload open (it
    # copies from the already self-staged $PluginDir, freeing the singleton
    # immediately).
    Write-Step 'agent-codespaces stamp; runtime deferred to first use'
    if (-not $SrcVersion) { Write-ServiceErr 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    Assert-SourceRuntime
    if ($script:SourceRuntimeIdentity) {
        $snapDir = Publish-SourceSnapshot
        Deploy-SelfProvisioningBinstub
    } else {
        $snapDir = Join-Path (Join-Path $InstallDir 'snapshots') $SrcVersion
        $snapTmp = "$snapDir.tmp-$PID"
        if (Test-Path $snapTmp) { Remove-Item $snapTmp -Recurse -Force -ErrorAction Stop }
        New-Item -ItemType Directory -Path $snapTmp -ErrorAction Stop | Out-Null
        $exclude = @('.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist', '.pytest_cache', '.mypy_cache', 'tests')
        Get-ChildItem -LiteralPath $PluginDir -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
            Copy-InstallSnapshotItem -Source $_.FullName -Destination (Join-Path $snapTmp $_.Name)
        }
        Materialize-SnapshotDependencies -SnapshotDir $snapTmp -PayloadCopied
        Deploy-SelfProvisioningBinstub -SnapshotSourcePath $snapTmp
        if (Test-Path $snapDir) { Remove-Item $snapDir -Recurse -Force -ErrorAction SilentlyContinue }
        Move-Item -LiteralPath $snapTmp -Destination $snapDir -Force
    }
    Assert-SourceSnapshot -Snapshot $snapDir
    if ($script:SourceRuntimeIdentity) {
        $py = Get-BootstrapPython
        if (-not $py) { throw 'Source redirect publication requires a bootstrap Python interpreter' }
        $nativeError = ''
        $result = Invoke-Hidden -FilePath $py -ArgList @(
            '-I', '-B', (Join-Path $ScriptDir 'versioned_runtime.py'),
            '--root', $InstallDir, 'publish-redirects', '--payload-dir', $snapDir,
            '--version', $SrcVersion, '--expected-source-identity', $script:SourceRuntimeIdentity
        ) -ErrorOutput ([ref]$nativeError)
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw "Source redirect publication failed (exit ${code}): $result$nativeError" }
    } else {
        [System.IO.File]::WriteAllText((Join-Path $InstallDir 'payload-dir'), $snapDir, $utf8NoBom)
        [System.IO.File]::WriteAllText((Join-Path $InstallDir 'stamped-version'), $SrcVersion, $utf8NoBom)
    }
    Write-ServiceOk "Snapshot: $snapDir"
    Write-ServiceOk 'Stamped: agent-codespaces binstub on PATH; runtime provisions on first use.'
}

# -- Dispatch --------------------------------------------------------------

$lifecycleMutex = $null
$lifecycleHeld = $false
$installTransaction = $null
try {
    $ScriptDir = $PSScriptRoot
    . (Join-Path $ScriptDir 'source-runtime.ps1')
    if (-not $WheelProfile -and $Action -in @('install', 'update', 'provision', 'dev')) {
        if (-not $script:CodespacesInstallerSelection) { Initialize-CodespacesBootstrap -Operation Prepare }
    } elseif ($Action -eq 'stamp' -and (
        (Test-Path Env:\COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN) -or
        (Test-Path -LiteralPath (Join-Path $PluginDir 'runtime-source.json')))) {
        Initialize-CodespacesBootstrap -Operation Inspect
    }
    if ($script:CodespacesInstallerSelection) {
        $script:UvCommand = $script:CodespacesInstallerSelection.Uv
        $env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON = $script:CodespacesInstallerSelection.Python
    }
    if ($Action -eq 'uninstall') {
        . (Join-Path $ScriptDir 'uninstall-runtime.ps1')
        Invoke-StatePreservingUninstall -AdmissionOnly
    }
    if ($Action -in @('install', 'update', 'provision', 'stamp', 'dev')) {
        Initialize-SourceRuntime
        if ($WheelProfile) {
            Initialize-NativeWheelRuntime -Python $WheelPython -Profile $WheelProfile `
                -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-codespaces' -Root $InstallDir
            $script:SourceVersion = $SrcVersion
        }
        if ($Action -eq 'dev' -and $script:SourceRuntimeIdentity) {
            throw 'A source-qualified payload cannot select a mutable development slot'
        }
    } else {
        $PackageVersion = $SrcVersion
        $SourceRuntimeIdentity = $null
    }
    if ($Action -ne 'status') {
        # Marketplace self-staging runs below $InstallDir. Move every contender
        # off that tree before it waits, not only uninstall itself: otherwise a
        # queued install/update can hold a CWD handle that makes the lock owner’s
        # concurrent uninstall fail while removing the runtime.
        $cwd = [IO.Directory]::GetCurrentDirectory()
        $installPrefix = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
        if ($cwd.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            Set-Location -LiteralPath $env:USERPROFILE
            [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
        }
        $lifecycleMutex = [System.Threading.Mutex]::new($false, 'Local\Copilot.AgentCodespaces.InstallLifecycle')
        try {
            $lifecycleHeld = $lifecycleMutex.WaitOne([TimeSpan]::FromMinutes(10))
        } catch [System.Threading.AbandonedMutexException] {
            $lifecycleHeld = $true
        }
        if (-not $lifecycleHeld) {
            throw 'Timed out waiting for another agent-codespaces lifecycle operation'
        }
        if (-not $DryRun -or $Action -ne 'uninstall') {
            . (Join-Path $ScriptDir 'install-transaction.ps1')
            $installTransaction = Enter-CodespacesInstallTransaction
        }
    }
    if ($Action -in @('install', 'update', 'provision', 'stamp', 'dev')) { Assert-SourceRuntime }
    if ($Action -in @('install', 'update', 'provision')) {
        . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
        Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
    }
    switch ($Action) {
        'install'   { Invoke-Install }
        'uninstall' { Invoke-Uninstall }
        'status'    { Invoke-Status }
        'update'    { Invoke-Update }
        'stamp'     { Invoke-Stamp }
        'provision' { Invoke-Install -RuntimeOnly }
        'dev'       { if (-not (Invoke-Dev)) { exit 1 } }
    }
} catch {
    Write-ServiceErr $_.Exception.Message
    exit 1
} finally {
    try {
        if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') {
            Stop-RuntimeConstruction
        }
    } finally {
    if ($lifecycleHeld) {
        try { $lifecycleMutex.ReleaseMutex() } catch { }
    }
    if ($installTransaction) { $installTransaction.Dispose() }
    if ($lifecycleMutex) { $lifecycleMutex.Dispose() }
    }
}
exit 0
