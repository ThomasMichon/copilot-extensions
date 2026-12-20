<#
.SYNOPSIS
    Install/update the agent-ssh runtime. PS5+ compatible.
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'update', 'status', 'uninstall', 'stamp', 'provision')]
    [string]$Action = 'install',
    [string]$InstallDir,
    [switch]$Force,

    # Preview mode for the 'uninstall' action: print what WOULD be removed
    # without touching the filesystem.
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

if ($Action -eq 'uninstall' -and -not $DryRun -and
    -not $env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE) {
    if (-not $InstallDir) { $InstallDir = Join-Path $env:USERPROFILE '.agent-ssh' }
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
    . (Join-Path $PSScriptRoot 'uninstall-runtime.ps1')
    $teardownPython = Get-UninstallPython
    if (-not $teardownPython) { throw 'Uninstall requires an existing external Python; nothing removed' }
    $teardownPayload = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $teardownProject = if ($env:COPILOT_PROJECT_DIR) {
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:COPILOT_PROJECT_DIR)
    } else { $ExecutionContext.SessionState.Path.CurrentFileSystemLocation.ProviderPath }
    $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT = $teardownProject
    $forward = @('-Action', 'uninstall', '-InstallDir', $InstallDir)
    if ($Force) { $forward += '-Force' }
    Invoke-Hidden -FilePath $teardownPython -ArgList (@(
        '-I', '-S', '-B', '-X', 'utf8', (Join-Path $PSScriptRoot 'command_binding.py'),
        '--payload-root', $teardownPayload, '--plugin-id', 'agent-ssh',
        '--legacy-root', $InstallDir, '--source-payload-root', $teardownPayload,
        '--project-root', $teardownProject, '--teardown', '--run-lifecycle', '--',
        (Get-Process -Id $PID).Path, '-NoProfile', '-NonInteractive',
        '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath
    ) + $forward) -StreamOutput
    exit $LASTEXITCODE
}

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


function Write-Ok      { param([string]$Msg) Write-Host "  [OK]   $Msg" -ForegroundColor Green }
function Write-Skip    { param([string]$Msg) Write-Host "  [SKIP] $Msg" -ForegroundColor Cyan }
function Write-Fail    { param([string]$Msg) Write-Host "  [FAIL] $Msg" -ForegroundColor Red }
function Write-Warn    { param([string]$Msg) Write-Host "  [WARN] $Msg" -ForegroundColor Yellow }
function Write-Step    { param([string]$Msg) Write-Host "  ...    $Msg" -ForegroundColor DarkGray }

. (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine\installer-engine.ps1')

function Install-AgentSshPackage {
    param(
        [Parameter(Mandatory = $true)][string]$Python,
        [Parameter(Mandatory = $true)][string]$Source,
        [string[]]$Dependencies = @(),
        [string]$UvCommand
    )

    if ($UvCommand) {
        $previousDirectory = [IO.Directory]::GetCurrentDirectory()
        Push-Location -LiteralPath $Source
        try {
            [IO.Directory]::SetCurrentDirectory($Source)
            $resolvedVenueCopilot = Resolve-VenueCopilot
            $dependencyArgs = @('--python', $Python, '--quiet', 'pyyaml>=6.0.3') + $Dependencies
            if ($resolvedVenueCopilot -and $Dependencies -contains $resolvedVenueCopilot) {
                $dependencyArgs += @('--reinstall-package', 'agent-venue-copilot')
            }
            $resolvedPluginResolve = Resolve-PluginResolve
            if ($resolvedPluginResolve -and $Dependencies -contains $resolvedPluginResolve) {
                $dependencyArgs += @('--reinstall-package', 'agent-plugin-resolve', '--refresh-package', 'agent-plugin-resolve')
            }
            $depResult = Invoke-UvPipInstallResilient -UvCommand $UvCommand -Arguments $dependencyArgs
            if ($depResult.ExitCode -ne 0) {
                if ($depResult.Output) { Write-Host ($depResult.Output | Out-String) }
                Write-Fail 'Selected dependency installation failed'
                return $false
            }
            $pkgResult = Invoke-UvPipInstallResilient -UvCommand $UvCommand -PayloadDirToScrub $Source -Arguments @('--python', $Python, $Source, '--quiet')
            if ($pkgResult.ExitCode -eq 0) { return $true }
            if ($pkgResult.Output) { Write-Host ($pkgResult.Output | Out-String) }
            Write-Fail "Canonical dependency installation exited $($pkgResult.ExitCode)"
            return $false
        } finally {
            Pop-Location
            [IO.Directory]::SetCurrentDirectory($previousDirectory)
        }
    }

    Write-Fail 'uv is required; unrestricted pip fallback is not supported'
    return $false
}

function Resolve-VendoredLib {
    param([Parameter(Mandatory)][string]$LibName)
    # 1. Vendored inside agent-ssh (marketplace install layout)
    $candidate = Join-Path $PluginDir "libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }
    if (Get-Item -LiteralPath (Join-Path $PluginDir 'runtime-source.json') -Force -ErrorAction SilentlyContinue) {
        throw "Source-qualified payload is missing its materialized library: $LibName"
    }

    # 2. Relative path (git checkout layout)
    $candidate = Join-Path $PluginDir "..\..\libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }

    # 3. Optional registry lookup uses only prepared Python and bundled support.
    $gitRepos = Join-Path $env:USERPROFILE '.git-repos'
    if (Test-Path $gitRepos) {
        $registryCallerPath = $env:PATH
        try {
            $readerDir = $PSScriptRoot
            if (-not [IO.File]::Exists((Join-Path $readerDir 'resolve_effective_config.py'))) {
                $readerDir = Join-Path $PSScriptRoot '../../agent-index/scripts'
            }
            foreach ($name in @('resolve_effective_config.py', 'config_schema.py', 'config_yaml.py')) {
                if (-not [IO.File]::Exists((Join-Path $readerDir $name))) {
                    throw 'Optional registry reader support is unavailable.'
                }
            }
            $python = Get-BootstrapPython
            if (-not $python) { throw 'Prepared registry interpreter is unavailable.' }
            . (Join-Path (Get-SshInstallerSupport) 'bootstrap-uv.ps1')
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
                '-I', '-S', '-B', '-X', 'utf8', '-c', $probe, $readerDir, $gitRepos, $LibName
            ) -Environment (Get-UvBootstrapEnvironment) -InputText '' -ErrorOutput ([ref]$nativeError) `
                -TimeoutMilliseconds 30000 -CleanupMilliseconds 3000 `
                -CaptureEncoding ([Text.UTF8Encoding]::new($false))
            if ($LASTEXITCODE -eq 0 -and $result) {
                return $result.Trim()
            }
        } catch { } finally { $env:PATH = $registryCallerPath }
    }

    # 4. Common checkout path (repo exists but registry absent/stale)
    $candidate = Join-Path $env:USERPROFILE "src\copilot-extensions\libs\$LibName"
    if (Test-Path (Join-Path $candidate 'pyproject.toml')) {
        return (Resolve-Path $candidate).Path
    }

    return $null
}

# Resolve the ssh-manager / agent-procutil / venue-copilot vendored libs
# (thin wrappers) -- all 3 are now consumed as `uv`-editable canonical
# references (vendor-pointer-generalization effort, Phase 1), so a dev
# checkout has no `$PluginDir\libs\<lib>` copy for any of them.
function Resolve-SshManager { return (Resolve-VendoredLib -LibName 'ssh-manager') }
function Resolve-AgentProcutil { return (Resolve-VendoredLib -LibName 'agent-procutil') }
function Resolve-DropinRegistry { return (Resolve-VendoredLib -LibName 'dropin-registry') }
function Resolve-VenueCopilot { return (Resolve-VendoredLib -LibName 'venue-copilot') }
function Resolve-Zdd { return (Resolve-VendoredLib -LibName 'zdd') }
function Resolve-RemoteLoginShell { return (Resolve-VendoredLib -LibName 'remote-login-shell') }
function Resolve-FleetContracts { return (Resolve-VendoredLib -LibName 'fleet-contracts') }
function Resolve-MachineTransport { return (Resolve-VendoredLib -LibName 'machine-transport') }
function Resolve-PluginResolve { return (Resolve-VendoredLib -LibName 'plugin-resolve') }

function Ensure-UvIndex {
    param([Parameter(Mandatory)][string]$UvCommand)
    if ($env:UV_INDEX_URL -or $env:UV_DEFAULT_INDEX) { return }
    $helper = Join-Path (Get-SshInstallerSupport) 'installer_pip_index.py'
    if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) {
        throw 'The index reader is not prepared; use the owning source-preparation flow.'
    }
    $python = Get-BootstrapPython
    if (-not $python) { throw 'The index reader requires prepared uv-managed bootstrap Python' }
    $sitePrefix = ''
    if ($env:VIRTUAL_ENV -and (Test-Path -LiteralPath (Join-Path $env:VIRTUAL_ENV 'pyvenv.cfg'))) {
        $sitePrefix = $env:VIRTUAL_ENV
    } elseif ($env:CONDA_PREFIX -and (Test-Path -LiteralPath (Join-Path $env:CONDA_PREFIX 'conda-meta') -PathType Container)) {
        $sitePrefix = $env:CONDA_PREFIX
    }
    if ($sitePrefix -and -not [IO.Path]::IsPathRooted($sitePrefix)) {
        $sitePrefix = [IO.Path]::GetFullPath((Join-Path (Get-Location).Path $sitePrefix))
    }
    $readerArguments = @('-I', '-B', '-X', 'utf8', $helper, '--uv', $UvCommand, '--json')
    if ($sitePrefix) { $readerArguments += @('--site-prefix', $sitePrefix) }
    $previousDirectory = [IO.Directory]::GetCurrentDirectory()
    Push-Location -LiteralPath $PluginDir
    try {
        [IO.Directory]::SetCurrentDirectory($PluginDir)
        $result = Invoke-NativeCapture { & $python @readerArguments }
    } finally {
        Pop-Location
        [IO.Directory]::SetCurrentDirectory($previousDirectory)
    }
    if ($result.ExitCode -ne 0) { throw "Package index configuration reader failed: $($result.Output)" }
    $idx = if ($result.Output) { $result.Output | ConvertFrom-Json } else { '' }
    if ($idx) {
        $env:UV_DEFAULT_INDEX = $idx
        Write-Step 'uv index derived from pip config (governed-feed bridge)'
    }
}

function New-SshApplicationVenv {
    $support = Get-SshInstallerSupport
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
        return (New-SignedVenv -VenvDir $VenvDir -VenvPython $VenvPython -PythonVersion '3.12' `
            -UvCommand $uvPath -RequireSignedBase ($env:OS -eq 'Windows_NT') -AllowExisting $true -WithoutPip)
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

$PluginDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PkgSrcDir = Join-Path $PluginDir 'src\agent_ssh'

if (-not $InstallDir) {
    $InstallDir = Join-Path $env:USERPROFILE '.agent-ssh'
}
$VenvDir  = Join-Path $InstallDir '.venv'
$LocalBin = Join-Path $env:USERPROFILE '.local\bin'

if ($env:OS -eq 'Windows_NT') {
    $VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
} else {
    $VenvPython = Join-Path $VenvDir 'bin/python'
}
$ManifestPath = Join-Path $InstallDir 'deploy-manifest.json'
$utf8NoBom = New-Object System.Text.UTF8Encoding $false

# === install-contract:v3 versioned-venv (agent-ssh: .venv-as-junction) ===
# Immutable per-version runtime (#581). Build the venv into versions/<version>
# and make the historical `.venv` path a junction into it, so the binstubs and
# deploy-manifest resolve through the link unchanged. agent-ssh is a CLI (no
# daemon). LinkDir/LinkPython is the stable `.venv` path; VenvDir/VenvPython is the
# versions/<v> slot (build + health-gate). ALWAYS versioned -- the env opt-out
# (COPILOT_EXT_NO_VERSIONED / AGENT_SSH_VERSIONED) and the legacy in-place fork are
# retired; the code below reads neither var.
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
        if ($env:OS -eq 'Windows_NT') { $VenvPython = Join-Path $VenvDir 'Scripts\python.exe' }
        else { $VenvPython = Join-Path $VenvDir 'bin/python' }
        $LinkDir = $VenvDir
        $LinkPython = $VenvPython
    }
}

function Invoke-VersionedActivate {
    Assert-SourceRuntimeIdentity
    <# CLI (no daemon): health-gate the freshly-built slot, swap the stable `.venv`
       junction onto it (first migration moves a legacy real `.venv` aside), then
       gc old slots keeping current + the previous-good. Returns $false on failure.
       No-op ($true) in legacy mode. #>
    if (-not $VersionedRuntime) { return $true }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path $VenvPython) { $VenvPython } else { $LinkPython }
    if (-not (Test-Path $py)) {
        if ($SourceRuntimeIdentity) { throw 'Source-qualified runtime interpreter is unavailable; refusing activation' }
        return $true
    }
    $prevEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & $VenvPython -c 'import agent_ssh' 2>$null
    $slotOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevEAP
    if (-not $slotOk) {
        Write-Fail "Fresh runtime slot failed its health gate (versions/$SrcVersion) -- not activating"
        return $false
    }
    if (-not (Invoke-VersionedMarkComplete)) { return $false }
    Assert-SourceRuntimeIdentity
    $prev = (& $py $vr --root $InstallDir --link-name '.venv' current 2>$null); $prev = ("$prev").Trim()
    & $py $vr --root $InstallDir --link-name '.venv' activate $SrcVersion --no-link 2>&1 |
        ForEach-Object { Write-Step $_ }
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Failed to activate versioned venv (.venv -> versions/$SrcVersion)"
        return $false
    }
    Write-Ok "Runtime version $SrcVersion active (.venv -> versions/$SrcVersion)"
    $prevEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $gcArgs = @($vr, '--root', $InstallDir, '--link-name', '.venv', 'gc', '--protect-pids')
    if ($prev) { $gcArgs += @('--keep', $prev) }
    & $LinkPython @gcArgs 2>&1 | ForEach-Object { Write-Step "gc: $_" }
    $ErrorActionPreference = $prevEAP
    return $true
}
# === end install-contract:v3 versioned-venv ===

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
    if ($WheelProfile) { return $WheelPython }
    if ($Action -eq 'uninstall') {
        . (Join-Path $PSScriptRoot 'uninstall-runtime.ps1')
        return Get-UninstallPython
    }
    if (-not $script:SshInstallerSelection) { Initialize-SshBootstrap -Operation Inspect }
    return $script:SshInstallerSelection.Python
}

function Get-PayloadHash {
    <# Cheap payload fingerprint for the completion marker (#935): sha256 of
       pyproject.toml + the vendored-lib version set. Never throws -> '' on error. #>
    if ($NativeWheelSelection) {
        $observed = Get-NativeWheelSelection -Python $WheelPython `
            -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-ssh' `
            -Expected $NativeWheelSelection
        return $observed.payload_hash
    }
    if ($SourceRuntimeIdentity) {
        Assert-SourceRuntimeIdentity
        return ($SourceRuntimeIdentity | ConvertFrom-Json).runtime_source.assembly_hash
    }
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

function Invoke-VersionedSlotClean {
    Assert-SourceRuntimeIdentity
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I $vr --root $InstallDir construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $wheelOptions = @{}
    if ($NativeWheelSelection) {
        $wheelOptions = @{
            WheelProfile = $WheelProfile; WheelDirectory = $WheelDirectory
            Payload = $PluginDir; Plugin = 'agent-ssh'
            UvCommand = $WheelUv; HealthModule = 'agent_ssh'; Repair = $Force
        }
    }
    $script:RuntimeConstructionReuse = Start-RuntimeConstruction `
        -Python $py -Helper $vr -Root $InstallDir -Version $SrcVersion `
        -PayloadHash (Get-PayloadHash) -LinkName (Split-Path -Leaf $LinkDir) @wheelOptions
    if ($NativeWheelSelection) {
        Set-SshRuntimeVersion $script:RuntimeConstructionSession.Version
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
    Complete-RuntimeConstruction -PayloadHash $actualHash -RetainHelpers:([bool]$NativeWheelSelection)
    return $true
}
# === end install-contract:v4 marker/toss helpers ===

function Get-SourceRuntimeIdentity {
    param([string]$Payload = $PluginDir, [string]$ExpectedVersion = '')
    $py = Get-BootstrapPython
    if (-not $py) { throw 'Source runtime validation requires a bootstrap Python interpreter' }
    $arguments = @('-I', '-B', (Join-Path $PSScriptRoot 'versioned_runtime_source.py'),
        '--payload', $Payload, '--package-version', $PackageVersion,
        '--plugin', 'agent-ssh', '--format', 'json')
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

function Write-Binstubs {
    param([string]$SnapshotSourcePath, [string]$SnapshotId, [string]$PayloadVersion)
    Write-SimpleBinstub `
        -CommandName 'agent-ssh' `
        -ModuleName 'agent_ssh' `
        -RuntimeRoot $InstallDir `
        -LocalBin $LocalBin `
        -InstallBinDir (Join-Path $InstallDir 'bin') `
        -SnapshotInstallerPath 'scripts\install.ps1' `
        -NoSelfProvisionEnv 'AGENT_SSH_NO_SELFPROVISION' `
        -ResolverPs1Source (Join-Path $PSScriptRoot 'resolve-runtime.ps1') `
        -ResolverShSource (Join-Path $PSScriptRoot 'resolve-runtime.sh') `
        -SnapshotSourcePath $SnapshotSourcePath -SnapshotId $SnapshotId -PayloadVersion $PayloadVersion
    if ($env:OS -ne 'Windows_NT') {
        $stubPath = Join-Path $LocalBin 'agent-ssh'
        $singleQuote = [string][char]39
        $installDirShellLiteral = $singleQuote + $InstallDir.Replace($singleQuote, $singleQuote + '\' + $singleQuote + $singleQuote) + $singleQuote
        $stubContent = @(
            '#!/usr/bin/env bash',
            'export PYTHONUTF8=1',
            "_root=$installDirShellLiteral",
            'AGENT_RT_PY=""',
            'if [ -f "$_root/bin/resolve-runtime.sh" ]; then AGENT_RT_ROOT="$_root"; . "$_root/bin/resolve-runtime.sh"; fi',
            '[ -n "$AGENT_RT_PY" ] && exec "$AGENT_RT_PY" -m agent_ssh "$@"',
            'echo "[agent-ssh] runtime not provisioned; run scripts/install.sh" >&2; exit 1'
        ) -join "`n"
        [System.IO.File]::WriteAllText($stubPath, $stubContent, $utf8NoBom)
        if (-not $IsWindows) { & chmod +x $stubPath 2>$null | Out-Null }
    }
}

function Resolve-SnapshotInstallerEngineSource {
    param([Parameter(Mandatory)][ValidateSet('ps1', 'sh')][string]$Ext)
    $localEngine = Join-Path $PSScriptRoot ("installer-engine.$Ext")
    if (Test-Path -LiteralPath $localEngine) { return $localEngine }
    return Join-Path (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine') ("installer-engine.$Ext")
}

function Materialize-SnapshotLibs {
    param([Parameter(Mandatory)][string]$SnapshotDir)
    $libsDir = Join-Path $SnapshotDir 'libs'
    if (-not (Test-Path $libsDir)) { New-Item -ItemType Directory -Path $libsDir -Force | Out-Null }
    foreach ($lib in @('agent-procutil', 'dropin-registry', 'ssh-manager', 'venue-copilot', 'zdd', 'remote-login-shell', 'fleet-contracts', 'machine-transport', 'plugin-resolve', 'update-driver', 'single-instance-lease', 'configuration-layers', 'cli-core', 'killswitch')) {
        $source = Resolve-VendoredLib -LibName $lib
        if (-not $source) { throw "Cannot locate required snapshot library: $lib" }
        $destination = Join-Path $libsDir $lib
        if ([System.IO.Path]::GetFullPath($source) -eq [System.IO.Path]::GetFullPath($destination)) {
            continue
        }
        Remove-Item -LiteralPath $destination -Recurse -Force -ErrorAction SilentlyContinue
        Copy-Item -LiteralPath $source -Destination $destination -Recurse -Force
    }
    $manifests = @((Join-Path $SnapshotDir 'pyproject.toml')) + @(
        Get-ChildItem -LiteralPath $libsDir -Directory | ForEach-Object {
            Join-Path $_.FullName 'pyproject.toml'
        }
    )
    foreach ($manifest in $manifests) {
        $text = [System.IO.File]::ReadAllText($manifest)
        $text = [regex]::Replace($text, '(?ms)(^\[tool\.uv\.sources\][ \t]*\r?\n)(.*?)(?=^\[|\z)', {
            param($table)
            $body = $table.Groups[2].Value
            foreach ($lib in @('agent-procutil', 'dropin-registry', 'ssh-manager', 'venue-copilot', 'zdd', 'remote-login-shell', 'fleet-contracts', 'machine-transport', 'plugin-resolve', 'update-driver', 'single-instance-lease', 'configuration-layers', 'cli-core', 'killswitch')) {
                $pattern = '(?m)^(?![ \t]*#)([^\r\n]*?)path\s*=\s*"\.\./\.\./libs/' + [regex]::Escape($lib) + '"([^\r\n]*)(\r?)$'
                $body = [regex]::Replace($body, $pattern, {
                    param($entry)
                    return $entry.Groups[1].Value + 'path = "libs/' + $lib + '"' + $entry.Groups[2].Value + $entry.Groups[3].Value
                })
            }
            $body = [regex]::Replace($body, '(?m)^(?![ \t]*#)([^\r\n]*\bpath\s*=\s*"[^"\r\n]*"[^\r\n]*)(\r?)$', {
                param($entry)
                return ($entry.Groups[1].Value -replace ',\s*editable\s*=\s*true', '') + $entry.Groups[2].Value
            })
            return $table.Groups[1].Value + $body
        })
        [System.IO.File]::WriteAllText($manifest, $text, $utf8NoBom)
    }
}

function Materialize-SnapshotInstallerEngine {
    param([Parameter(Mandatory)][string]$SnapshotDir)
    $scriptsDir = Join-Path $SnapshotDir 'scripts'
    if (-not (Test-Path $scriptsDir)) { New-Item -ItemType Directory -Path $scriptsDir -Force | Out-Null }
    foreach ($name in @('installer-engine.ps1', 'installer-engine.sh')) {
        $ext = [System.IO.Path]::GetExtension($name).TrimStart('.')
        $source = Resolve-SnapshotInstallerEngineSource -Ext $ext
        $destination = Join-Path $scriptsDir $name
        if ([System.IO.Path]::GetFullPath($source) -ne [System.IO.Path]::GetFullPath($destination)) {
            Copy-Item -LiteralPath $source -Destination $destination -Force
        }
    }
    $support = Get-SshInstallerSupport
    foreach ($name in @(
        'installer_pip_index.py', 'installer_dependency_policy.py', 'installer_dependency_config.py',
        'resolve_effective_config.py', 'config_schema.py', 'config_yaml.py',
        'bootstrap-uv.sh', 'bootstrap-uv.ps1', 'installer-instance-python-version.txt',
        'native_owned.sh', 'native_capture.sh', 'bootstrap-capture.ps1', 'bootstrap-capture.exe'
    )) {
        $source = Join-Path $PSScriptRoot $name
        if (-not [IO.File]::Exists($source)) {
            $source = if ($name -in @('native_owned.sh', 'native_capture.sh')) {
                Join-Path $PSScriptRoot "../../../libs/agent-procutil/src/agent_procutil/$name"
            } elseif ($name -in @('resolve_effective_config.py', 'config_schema.py', 'config_yaml.py')) {
                Join-Path $PSScriptRoot "../../agent-index/scripts/$name"
            } else { Join-Path $support $name }
        }
        if (-not [IO.File]::Exists($source) -and $name -like 'bootstrap-capture.*') {
            $source = Join-Path $PSScriptRoot "_bootstrap_python/$name"
        }
        if (-not [IO.File]::Exists($source)) { throw "Snapshot installer support is unavailable: $name" }
        $destination = Join-Path $scriptsDir $name
        if ([IO.Path]::GetFullPath($source) -ne [IO.Path]::GetFullPath($destination)) {
            Copy-Item -LiteralPath $source -Destination $destination -Force
        }
    }
    $installSh = Join-Path $scriptsDir 'install.sh'
    if (Test-Path $installSh) {
        $shText = [System.IO.File]::ReadAllText($installSh)
        $shText = $shText.Replace('. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"', '. "$SCRIPT_DIR/installer-engine.sh"')
        [System.IO.File]::WriteAllText($installSh, $shText, $utf8NoBom)
    }
    $installPs1 = Join-Path $scriptsDir 'install.ps1'
    if (Test-Path $installPs1) {
        $ps1Text = [System.IO.File]::ReadAllText($installPs1)
        $ps1Text = $ps1Text.Replace('. (Join-Path $PSScriptRoot ''..\..\..\libs\installer-engine\installer-engine.ps1'')', '. (Join-Path $PSScriptRoot ''installer-engine.ps1'')')
        [System.IO.File]::WriteAllText($installPs1, $ps1Text, $utf8NoBom)
    }
}

function Get-SnapshotSourceMarkerPath {
    param([Parameter(Mandatory)][string]$SnapshotDir)
    return Join-Path $SnapshotDir '.source-payload-path'
}

function Get-SnapshotVersionMarkerPath {
    param([Parameter(Mandatory)][string]$SnapshotDir)
    return Join-Path $SnapshotDir '.snapshot-version'
}

function ConvertTo-AgentSshVersionKey {
    param([string]$Value)
    if ($Value -notmatch '^(\d+)\.(\d+)\.(\d+)(?:-dev(\d+))?$') { return "1:$Value" }
    $build = if ($Matches[4]) { [int]$Matches[4] } else { [int]::MaxValue }
    return ('0:{0:D20}.{1:D20}.{2:D20}.{3}.{4:D20}' -f [int]$Matches[1], [int]$Matches[2], [int]$Matches[3], $(if ($Matches[4]) { 0 } else { 1 }), $build)
}

function Test-AgentSshVersionGreater {
    param([string]$Left, [string]$Right)
    return [string]::CompareOrdinal((ConvertTo-AgentSshVersionKey $Left), (ConvertTo-AgentSshVersionKey $Right)) -gt 0
}

function Test-PublishedSnapshotIsNewer {
    param(
        [string]$SnapshotDir,
        [string]$SourcePath,
        [string]$SourceVersion
    )
    if (-not $SnapshotDir -or -not (Test-Path $SnapshotDir)) { return $false }
    $sourceMarker = Get-SnapshotSourceMarkerPath -SnapshotDir $SnapshotDir
    $versionMarker = Get-SnapshotVersionMarkerPath -SnapshotDir $SnapshotDir
    if (-not (Test-Path $sourceMarker) -or -not (Test-Path $versionMarker)) { return $false }
    $publishedSource = (Get-Content -LiteralPath $sourceMarker -Raw).Trim()
    $publishedVersion = (Get-Content -LiteralPath $versionMarker -Raw).Trim()
    if (-not $publishedSource -or -not $publishedVersion) { return $false }
    if ($publishedSource -ne $SourcePath) { return $false }
    return Test-AgentSshVersionGreater $publishedVersion $SourceVersion
}

function Test-SnapshotReusable {
    param(
        [string]$SnapshotDir,
        [string]$SourceKind,
        [string]$SourcePath,
        [string]$SourceVersion
    )
    if ($SourceKind -eq 'local') { return $false }
    if (-not $SnapshotDir -or -not (Test-Path $SnapshotDir)) { return $false }
    if (-not $SourceRuntimeIdentity -and
        -not (Test-Path -LiteralPath (Join-Path $SnapshotDir 'snapshot-provenance.json') -PathType Leaf)) {
        return $false
    }
    foreach ($rel in @(
        'scripts\installer-engine.sh',
        'scripts\installer-engine.ps1',
        'libs\agent-procutil\pyproject.toml',
        'libs\ssh-manager\pyproject.toml',
        'libs\venue-copilot\pyproject.toml',
        'libs\zdd\pyproject.toml',
        'libs\remote-login-shell\pyproject.toml',
        'libs\fleet-contracts\pyproject.toml',
        'libs\machine-transport\pyproject.toml',
        'libs\plugin-resolve\pyproject.toml',
        'libs\cli-core\pyproject.toml',
        'libs\killswitch\pyproject.toml'
    )) {
        if (-not (Test-Path (Join-Path $SnapshotDir $rel))) { return $false }
    }
    if (-not (Test-Path (Get-SnapshotVersionMarkerPath -SnapshotDir $SnapshotDir))) { return $false }
    if (((Get-Content -LiteralPath (Get-SnapshotVersionMarkerPath -SnapshotDir $SnapshotDir) -Raw).Trim()) -ne $SourceVersion) { return $false }
    if (-not (Test-Path (Get-SnapshotSourceMarkerPath -SnapshotDir $SnapshotDir))) { return $false }
    if (((Get-Content -LiteralPath (Get-SnapshotSourceMarkerPath -SnapshotDir $SnapshotDir) -Raw).Trim()) -ne $SourcePath) { return $false }
    return $true
}

function Get-CurrentSnapshotPath {
    $payloadPath = Join-Path $InstallDir 'payload-dir'
    if (-not (Test-Path $payloadPath)) { return '' }
    try { return ([System.IO.File]::ReadAllText($payloadPath)).Trim() } catch { return '' }
}

function Acquire-StampPublicationLock {
    $lockPath = Join-Path $InstallDir '.stamp-publication.lock'
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        try {
            return [System.IO.File]::Open(
                $lockPath,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
        } catch [System.IO.IOException] {
            Start-Sleep -Milliseconds 200
        }
    }
    throw "Timed out acquiring stamp publication lock: $lockPath"
}

function Invoke-Stamp {
    # Fast base install (#1393, snapshot slot model): copy the payload SOURCE
    # into a per-version snapshot under ~/.agent-ssh/snapshots/<ver>/, record
    # markers, and deploy the self-provisioning binstub -- deferring the heavy
    # venv build to the binstub's first use. No venv, no uv; fits a sessionStart
    # grace window and NEVER holds the marketplace payload open (it copies from
    # the already self-staged $PluginDir, freeing the singleton immediately).
    Write-Step 'agent-ssh stamp; runtime deferred to first use'
    if (-not $SrcVersion) { Write-Fail 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    $stampPublicationLock = Acquire-StampPublicationLock
    try {
        Assert-SourceRuntimeIdentity
        $sourcePath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
        $sourceKind = Get-SourceKind -PluginPath $sourcePath
        $currentSnapshot = Get-CurrentSnapshotPath
        if (Test-PublishedSnapshotIsNewer -SnapshotDir $currentSnapshot -SourcePath $sourcePath -SourceVersion $SrcVersion) {
            Write-Skip "Published snapshot $currentSnapshot is newer than $SrcVersion; leaving payload-dir unchanged"
            Write-Binstubs
            return
        }
        if (Test-SnapshotReusable -SnapshotDir $currentSnapshot -SourceKind $sourceKind -SourcePath $sourcePath -SourceVersion $SrcVersion) {
            Assert-SourceRuntimeIdentity -Payload $currentSnapshot
            if ($SourceRuntimeIdentity) {
                Write-Binstubs
            } else {
                Write-Binstubs -SnapshotSourcePath $currentSnapshot `
                    -SnapshotId (Split-Path -Leaf $currentSnapshot) -PayloadVersion $SrcVersion
            }
            if ($SourceRuntimeIdentity) {
                $py = Get-BootstrapPython
                if (-not $py) { throw 'Source redirect publication requires a bootstrap Python interpreter' }
                Assert-SourceRuntimeIdentity
                $nativeError = ''
                $result = Invoke-Hidden -FilePath $py -ArgList @(
                    '-I', '-B', (Join-Path $PSScriptRoot 'versioned_runtime.py'),
                    '--root', $InstallDir, 'publish-redirects', '--payload-dir', $currentSnapshot,
                    '--version', $SrcVersion, '--expected-source-identity', $SourceRuntimeIdentity
                ) -ErrorOutput ([ref]$nativeError)
                $code = $LASTEXITCODE
                if ($code -ne 0) { throw "Source redirect publication failed (exit ${code}): $result$nativeError" }
            } else {
                $payloadTmp = Join-Path $InstallDir ("payload-dir.$PID.tmp")
                [System.IO.File]::WriteAllText($payloadTmp, $currentSnapshot, $utf8NoBom)
                Move-Item -LiteralPath $payloadTmp -Destination (Join-Path $InstallDir 'payload-dir') -Force
            }
            Write-Ok "Stamped: reused snapshot $currentSnapshot"
            return
        }

        $snapDir = Join-Path (Join-Path $InstallDir 'snapshots') ($SrcVersion + '-' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfff') + "-$PID")
        $snapTmp = "$snapDir.tmp-$PID"
        if (Test-Path $snapTmp) { Remove-Item $snapTmp -Recurse -Force -ErrorAction SilentlyContinue }
        New-Item -ItemType Directory -Path $snapTmp -Force | Out-Null
        # Copy everything needed to `uv pip install .` from the slot (src, libs,
        # scripts, pyproject, plugin.json, hooks, README); skip VCS/build/test junk.
        $exclude = @('.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist', '.pytest_cache', '.mypy_cache', 'tests',
            'snapshot-provenance.json')
        if ($SourceRuntimeIdentity) { $exclude = @() }
        Get-ChildItem -LiteralPath $PluginDir -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $snapTmp $_.Name) -Recurse -Force
        }
        if ($SourceRuntimeIdentity) {
            Assert-SourceRuntimeIdentity -Payload $snapTmp
            Assert-SourceRuntimeIdentity
        } else {
            Materialize-SnapshotLibs -SnapshotDir $snapTmp
            Materialize-SnapshotInstallerEngine -SnapshotDir $snapTmp
        }
        $currentSnapshot = Get-CurrentSnapshotPath
        if (Test-PublishedSnapshotIsNewer -SnapshotDir $currentSnapshot -SourcePath $sourcePath -SourceVersion $SrcVersion) {
            Remove-Item -LiteralPath $snapTmp -Recurse -Force -ErrorAction SilentlyContinue
            Write-Skip "Published snapshot $currentSnapshot is newer than $SrcVersion; skipping older snapshot publication"
            Write-Binstubs
            return
        }
        if ($SourceRuntimeIdentity) {
            [IO.Directory]::Move($snapTmp, $snapDir)
        } else {
            Move-Item -LiteralPath $snapTmp -Destination $snapDir -Force
        }
        if (-not $SourceRuntimeIdentity) {
            [System.IO.File]::WriteAllText((Get-SnapshotSourceMarkerPath -SnapshotDir $snapDir), $sourcePath, $utf8NoBom)
            [System.IO.File]::WriteAllText((Get-SnapshotVersionMarkerPath -SnapshotDir $snapDir), $SrcVersion, $utf8NoBom)
        }
        Assert-SourceRuntimeIdentity -Payload $snapDir
        Assert-SourceRuntimeIdentity
        if ($SourceRuntimeIdentity) {
            Write-Binstubs
        } else {
            Write-Binstubs -SnapshotSourcePath $snapDir `
                -SnapshotId (Split-Path -Leaf $snapDir) -PayloadVersion $SrcVersion
        }
        if ($SourceRuntimeIdentity) {
            $py = Get-BootstrapPython
            if (-not $py) { throw 'Source redirect publication requires a bootstrap Python interpreter' }
            $nativeError = ''
            $result = Invoke-Hidden -FilePath $py -ArgList @(
                '-I', '-B', (Join-Path $PSScriptRoot 'versioned_runtime.py'),
                '--root', $InstallDir, 'publish-redirects', '--payload-dir', $snapDir,
                '--version', $SrcVersion, '--expected-source-identity', $SourceRuntimeIdentity
            ) -ErrorOutput ([ref]$nativeError)
            $code = $LASTEXITCODE
            if ($code -ne 0) { throw "Source redirect publication failed (exit ${code}): $result$nativeError" }
        } else {
            $payloadTmp = Join-Path $InstallDir ("payload-dir.$PID.tmp")
            [System.IO.File]::WriteAllText($payloadTmp, $snapDir, $utf8NoBom)
            Move-Item -LiteralPath $payloadTmp -Destination (Join-Path $InstallDir 'payload-dir') -Force
            $versionTmp = Join-Path $InstallDir ("stamped-version.$PID.tmp")
            [System.IO.File]::WriteAllText($versionTmp, $SrcVersion, $utf8NoBom)
            Move-Item -LiteralPath $versionTmp -Destination (Join-Path $InstallDir 'stamped-version') -Force
        }
        Write-Ok "Snapshot: $snapDir"
        Write-Ok 'Stamped: agent-ssh binstub on PATH; runtime provisions on first use.'
    } finally {
        if ($stampPublicationLock) { $stampPublicationLock.Dispose() }
    }
}

# === install-transaction lock (fail-closed) ===
# Serializes every mutating action of this runtime (stamp/install/update/
# provision): one exclusive, OS-held handle on $InstallDir\.install.lock for the
# whole build + publish transaction. A concurrent run waits up to the timeout
# (COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC, default 300s) and then FAILS -- it
# never proceeds unlocked. The OS drops the handle if this process dies.
$script:InstallLockHandle = $null

function Get-InstallLockTimeoutSec {
    $value = 0
    $raw = [string]$env:COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC
    if ($raw -and [int]::TryParse($raw, [ref]$value) -and $value -gt 0) { return $value }
    return 300
}

function Enter-InstallLock {
    param([int]$TimeoutSec = (Get-InstallLockTimeoutSec))
    try {
        if (-not (Test-Path -LiteralPath $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }
    } catch {
        Write-Fail "Install-lock error: $($_.Exception.Message)"
        return $false
    }
    $lockPath = Join-Path $InstallDir '.install.lock'
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ($true) {
        try {
            $fs = [System.IO.File]::Open(
                $lockPath,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
            try {
                $stamp = [System.Text.Encoding]::UTF8.GetBytes("pid=$PID at=$((Get-Date).ToUniversalTime().ToString('o'))")
                $fs.SetLength(0)
                $fs.Write($stamp, 0, $stamp.Length)
                $fs.Flush()
            } catch { }
            $script:InstallLockHandle = $fs
            return $true
        } catch [System.IO.IOException] {
            # Win32 sharing/lock violation, or (non-Windows) the advisory lock
            # .NET takes for FileShare.None: another install holds the lock.
            $win32 = $_.Exception.HResult -band 0xFFFF
            if ($win32 -eq 32 -or $win32 -eq 33 -or $env:OS -ne 'Windows_NT') {
                if ((Get-Date) -ge $deadline) { return $false }
                Start-Sleep -Milliseconds 750
            } else {
                Write-Fail "Install-lock IO error: $($_.Exception.Message)"
                return $false
            }
        } catch {
            Write-Fail "Install-lock error: $($_.Exception.Message)"
            return $false
        }
    }
}

function Exit-InstallLock {
    if ($script:InstallLockHandle) {
        try { $script:InstallLockHandle.Close(); $script:InstallLockHandle.Dispose() } catch { }
        $script:InstallLockHandle = $null
    }
}
# === end install-transaction lock ===

function Set-SshRuntimeVersion([string]$Version) {
    $script:SrcVersion = $Version
    $script:VenvDir = Join-Path (Join-Path $InstallDir 'versions') $Version
    $script:VenvPython = if ($env:OS -eq 'Windows_NT') {
        Join-Path $VenvDir 'Scripts\python.exe'
    } else { Join-Path $VenvDir 'bin/python' }
    $script:LinkDir = $VenvDir
    $script:LinkPython = $VenvPython
}

$PackageVersion = $SrcVersion
$NativeWheelSelection = $null
. (Join-Path $PSScriptRoot 'installer-bootstrap.ps1')
$script:SshInstallerSelection = $null
if (-not $WheelProfile -and -not $DryRun -and $Action -in @('install', 'update', 'provision')) {
    Initialize-SshBootstrap -Operation Prepare
} elseif (-not $WheelProfile -and $Action -in @('stamp', 'status') -and (
    (Test-Path Env:\COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN) -or
    (Get-Item -LiteralPath (Join-Path $PluginDir 'runtime-source.json') -Force -ErrorAction SilentlyContinue)
)) {
    Initialize-SshBootstrap -Operation Inspect
}
Initialize-SourceRuntime
if ($WheelProfile) {
    $NativeWheelSelection = Get-NativeWheelSelection -Python $WheelPython `
        -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
        -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-ssh'
    Set-SshRuntimeVersion $NativeWheelSelection.runtime_version
}
if ($Action -eq 'uninstall') {
    . (Join-Path $PSScriptRoot 'uninstall-runtime.ps1')
    Invoke-StatePreservingUninstall -AdmissionOnly
}
$needsInstallLock = ($Action -in @('install', 'update', 'stamp', 'provision')) -or
    ($Action -eq 'uninstall' -and -not $DryRun)
if ($needsInstallLock -and -not (Enter-InstallLock)) {
    Write-Fail "Could not acquire the install transaction lock ($(Join-Path $InstallDir '.install.lock')) within $(Get-InstallLockTimeoutSec)s -- another install is still running; refusing to proceed unlocked"
    exit 1
}

try {
Assert-SourceRuntimeIdentity
if ($Action -in @('install', 'update', 'provision') -and -not $DryRun) {
    . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
    Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
}
if ($Action -eq 'stamp') { Invoke-Stamp; exit 0 }

if ($Action -eq 'status') {
    Write-Host '=== agent-ssh status ===' -ForegroundColor Cyan
    if (Test-Path $LinkPython) { Write-Ok "Venv: $LinkDir" } else { Write-Skip "Venv missing: $LinkDir" }
    $ps1 = Join-Path $LocalBin 'agent-ssh.ps1'
    $cmd = Join-Path $LocalBin 'agent-ssh.cmd'
    if (Test-Path $ps1) { Write-Ok "Binstub: $ps1 (+ .cmd fallback)" } elseif (Test-Path $cmd) { Write-Skip "Only fallback binstub exists: $cmd" } else { Write-Skip "Binstub missing: $ps1" }
    if (Test-Path $ManifestPath) { Write-Ok "Deploy manifest: $ManifestPath" } else { Write-Skip 'Deploy manifest missing' }
    exit 0
}

if ($Action -eq 'uninstall') {
    . (Join-Path $PSScriptRoot 'uninstall-runtime.ps1')
    Invoke-StatePreservingUninstall -Preview:$DryRun
    if ($DryRun) {
        Write-Host 'agent-ssh uninstall dry run complete -- nothing was changed' -ForegroundColor Yellow
        exit 0
    }
    Write-Ok 'agent-ssh runtime removed (durable, unknown and coordination state retained)'
    exit 0
}

Write-Step 'agent-ssh install'

if (-not (Test-Path $PkgSrcDir)) {
    Write-Fail "Package source not found at $PkgSrcDir"
    exit 1
}

if ($WheelProfile) {
    $uvPath = (Get-Command $WheelUv -CommandType Application -ErrorAction Stop).Source
} else {
    $uvPath = Ensure-Uv -InstallRoot $InstallDir
}

foreach ($dir in @($InstallDir, $LocalBin)) {
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
}
Write-Ok "Directories: $InstallDir"

# -- Deploy the session-start hook (version-gated runtime reconcile) --
# hooks.json runs ~/.agent-ssh/bin/bootstrap-check.ps1 at session start; it
# re-runs this installer only when the deployed version drifts from the payload.
$BinHookDir = Join-Path $InstallDir 'bin'
if (-not (Test-Path $BinHookDir)) { New-Item -ItemType Directory -Path $BinHookDir -Force | Out-Null }
foreach ($h in @('killswitch_mutation.py', 'bootstrap-check.ps1', 'bootstrap-check.sh', 'bootstrap-killswitch-json-query.awk', 'bootstrap-killswitch-uv.sh', 'bootstrap-killswitch-python-version.txt', 'bootstrap-killswitch-guard.ps1', 'bootstrap-killswitch-guard.sh', 'emit-mesh-pointer.ps1', 'emit-mesh-pointer.sh')) {
    $hSrc = Join-Path $PSScriptRoot $h
    if (Test-Path $hSrc) { Copy-Item $hSrc (Join-Path $BinHookDir $h) -Force }
}
Write-Ok "Session-start hook: $BinHookDir\bootstrap-check.ps1"

[void](Invoke-VersionedSlotClean)
if (-not $script:RuntimeConstructionReuse) {
if (-not $WheelProfile) { Ensure-UvIndex -UvCommand $uvPath }
if ($Force -or -not (Test-Path $VenvPython)) {
    Invoke-VersionedSlotClean
    $created = if ($WheelProfile) {
        New-SignedVenv -VenvDir $VenvDir -VenvPython $VenvPython -PythonVersion '3.12' `
            -UvCommand $uvPath -RequireSignedBase ($env:OS -eq 'Windows_NT') -AllowExisting $true -WithoutPip
    } else {
        New-SshApplicationVenv
    }
    if (-not $created) {
        Write-Fail "Failed to create managed venv at $VenvDir"
        exit 1
    }
    if (-not (Test-Path $VenvPython)) {
        Write-Fail "Venv creation failed -- $VenvPython not found"
        exit 1
    }
    Write-Ok 'Venv created'
} else {
    Write-Skip 'Venv already exists'
}

$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
Remove-ConsoleTrampolines -VenvDir $VenvDir
$agentProcutilDir = Resolve-AgentProcutil
if (-not $agentProcutilDir) {
    Write-Fail 'Cannot locate agent-procutil library'
    exit 1
}
$sshManagerDir = Resolve-SshManager
if (-not $sshManagerDir) {
    Write-Fail 'Cannot locate ssh-manager library'
    exit 1
}
$venueCopilotDir = Resolve-VenueCopilot
if (-not $venueCopilotDir) {
    Write-Fail 'Cannot locate venue-copilot library'
    exit 1
}
$zddDir = Resolve-Zdd
if (-not $zddDir) {
    Write-Fail 'Cannot locate zdd library'
    exit 1
}
$remoteLoginShellDir = Resolve-RemoteLoginShell
if (-not $remoteLoginShellDir) {
    Write-Fail 'Cannot locate remote-login-shell library'
    exit 1
}
$fleetContractsDir = Resolve-FleetContracts
if (-not $fleetContractsDir) {
    Write-Fail 'Cannot locate fleet-contracts library'
    exit 1
}
$machineTransportDir = Resolve-MachineTransport
if (-not $machineTransportDir) {
    Write-Fail 'Cannot locate machine-transport library'
    exit 1
}
$dropinRegistryDir = Resolve-DropinRegistry
if (-not $dropinRegistryDir) {
    Write-Fail 'Cannot locate dropin-registry library'
    exit 1
}
$vendoredDependencies = @(
    $agentProcutilDir,
    $dropinRegistryDir,
    $sshManagerDir,
    $venueCopilotDir,
    $zddDir,
    $remoteLoginShellDir,
    $fleetContractsDir,
    $machineTransportDir,
    (Resolve-PluginResolve)
)
if (-not $vendoredDependencies[-1]) {
    Write-Fail 'Cannot locate plugin-resolve library'
    exit 1
}
$pkgInstalled = Install-AgentSshPackage `
    -Python $VenvPython `
    -Source $PluginDir `
    -Dependencies $vendoredDependencies `
    -UvCommand $uvPath
$ErrorActionPreference = $prevEAP
if (-not $pkgInstalled) {
    Write-Fail 'Failed to install agent-ssh package into venv'
    exit 1
}
Remove-ConsoleTrampolines -VenvDir $VenvDir
Write-Ok 'Package installed: agent-ssh'

}

# Versioned layout (#581): health-gate the slot + swap the `.venv` junction.
# Source manifest inputs are captured before activation.
if ($SourceRuntimeIdentity) {
    Assert-SourceRuntimeIdentity
    $sourceManifestHash = Get-PayloadHash
    $sourceManifestPath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
    $sourceMarker = Get-SnapshotSourceMarkerPath -SnapshotDir $PluginDir
    if (Test-Path $sourceMarker) { $sourceManifestPath = (Get-Content -LiteralPath $sourceMarker -Raw).Trim() }
    $sourceManifestGit = Get-GitInfo -Path (Split-Path $sourceManifestPath)
}
if (-not (Invoke-VersionedActivate)) { exit 1 }

if (-not $SourceRuntimeIdentity) { Assert-SourceRuntimeIdentity }
Write-Binstubs

$sourcePath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
$snapshotSourceMarker = Get-SnapshotSourceMarkerPath -SnapshotDir $PluginDir
if ($SourceRuntimeIdentity) {
    $sourcePath = $sourceManifestPath
} elseif (Test-Path $snapshotSourceMarker) {
    $sourcePath = (Get-Content -LiteralPath $snapshotSourceMarker -Raw).Trim()
}
$sourcePublication = [bool]$env:COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN
$manifest = Write-DeployManifest `
    -Service 'agent-ssh' `
    -Plugin 'agent-ssh' `
    -InstallPath $InstallDir `
    -PluginPath $PluginDir `
    -VenvPath $LinkDir `
    -GetSourceKind ${function:Get-SourceKind} `
    -GetGitInfo {
        param($path)
        if ($SourceRuntimeIdentity) { $sourceManifestGit }
        else { Get-GitInfo -Path $path }
    } `
    -SourcePathOverride $sourcePath `
    -VersionOverride $PackageVersion `
    -AdditionalFields $(if ($SourceRuntimeIdentity) {
        $fields = @{}
        ($SourceRuntimeIdentity | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $fields[$_.Name] = $_.Value }
        $fields
    } elseif ($NativeWheelSelection) { @{runtime_version = $SrcVersion} } else { @{} }) `
    -PayloadHash $(if ($SourceRuntimeIdentity) { $sourceManifestHash } else { Get-PayloadHash }) `
    -PassThru:$sourcePublication
if ($sourcePublication) {
    $publicationProject = if ($env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT) {
        $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT
    } else { (Get-Location).Path }
    $result = Invoke-Hidden -FilePath (Get-BootstrapPython) -ArgList @(
        '-I', '-B', '-X', 'utf8', (Join-Path $PluginDir 'scripts/command_binding.py'),
        '--payload-root', $PluginDir, '--source-payload-root', $sourcePath,
        '--plugin-id', 'agent-ssh', '--legacy-root', $InstallDir,
        '--project-root', $publicationProject, '--publish-legacy', '--write-manifest'
    ) -InputText ($manifest | ConvertTo-Json -Depth 8 -ErrorAction Stop)
    if ($LASTEXITCODE -ne 0) {
        throw "Command ownership validation refused SSH source manifest publication: $result"
    }
    Write-Ok "Deploy manifest written (source: $($manifest.source.kind))"
}

$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
$importOk = $false
for ($i = 0; $i -lt 3; $i++) {
    & $LinkPython -c 'import agent_ssh' 2>$null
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

Write-Ok 'agent-ssh install'
Write-Host '  Try: agent-ssh version' -ForegroundColor DarkGray
exit 0
} finally {
    try {
        if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') {
            Stop-RuntimeConstruction
        }
    } finally {
        Exit-InstallLock
    }
}
