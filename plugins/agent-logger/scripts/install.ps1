<#
.SYNOPSIS
    Agent Logger -- session-sync installer (Windows).

.DESCRIPTION
    Installs the agent-logger runtime into the selected install root (default:
    ~/.agent-logger, or -InstallDir for an explicit scoped root), then
    preserves scheduling by default. Explicit scheduling can run
    `session-sync run --prune` every 4 hours. The runtime is the venv's
    python invoked as `python -m agent_logger.sync.engine` (the console-script
    .exe is not relied upon, matching the other plugins' Smart App Control
    posture). The scheduled task runs through a durable PowerShell launcher so
    the sync flow keeps the scoped runtime home and never flashes a console
    window.

    Run from the repo root:
      pwsh -File plugins\agent-logger\scripts\install.ps1 install
      pwsh -File plugins\agent-logger\scripts\install.ps1 status

.PARAMETER Action
    Lifecycle action: install | update | uninstall | status; task-retire removes
    only the owned scheduling registration, without selecting incoming code.

.PARAMETER InstallDir
    Override the runtime install directory (default: ~/.agent-logger).
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'update', 'uninstall', 'status', 'stamp', 'provision', 'task-retire')]
    [string]$Action = 'status',

    [Alias('install-dir')]
    [string]$InstallDir,

    [string]$BootstrapPython,

    # Preview mode for uninstall/task-retire: print what WOULD be removed
    # without touching the scheduled task or binstubs.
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
    $BootstrapPython = $WheelPython
}
$NativeWheelSelection = $null
. (Join-Path $PSScriptRoot 'installer-bootstrap.ps1')
$script:LoggerInstallerSelection = $null


if ($Action -eq 'uninstall' -and $InstallDir) {
    if (($InstallDir -split '[\\/]') -contains '..') {
        throw 'Logger uninstall requires a root without parent-traversal components'
    }
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
    $PSBoundParameters['InstallDir'] = $InstallDir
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

# Refuse running the legacy .venv/bin installer against a new-footprint
# application root (~/.copilot-extensions/apps/agent-logger or any root whose
# versions/ slots carry application.json) so it can never overwrite
# apps/agent-logger/current-version.
function Assert-NotNewFootprintTarget {
    param([string]$TargetRoot, [bool]$ExplicitInstallDir)
    $profileRoot = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    $normalizedTarget = [IO.Path]::GetFullPath($TargetRoot).TrimEnd('\', '/')
    if ($profileRoot) {
        $appsPrefix = [IO.Path]::GetFullPath((Join-Path $profileRoot '.copilot-extensions\apps')).TrimEnd('\', '/')
        if (
            $normalizedTarget.Equals($appsPrefix, [StringComparison]::OrdinalIgnoreCase) -or
            $normalizedTarget.StartsWith($appsPrefix + '\', [StringComparison]::OrdinalIgnoreCase) -or
            $normalizedTarget.StartsWith($appsPrefix + '/', [StringComparison]::OrdinalIgnoreCase)
        ) {
            throw ("Refusing to run legacy agent-logger install.ps1 against new-footprint application root '$normalizedTarget'. " +
                'Manage new-footprint applications via worktree-manager/bootstrap (application.json __source-start reconciles Windows scheduling when windows_scheduled_task: enabled is set in config.yaml).')
        }
    }
    $versionsDir = Join-Path $normalizedTarget 'versions'
    if (Test-Path -LiteralPath $versionsDir -PathType Container) {
        $hasAppSlot = @(Get-ChildItem -LiteralPath $versionsDir -Directory -ErrorAction SilentlyContinue | Where-Object {
            Test-Path -LiteralPath (Join-Path $_.FullName 'application.json') -PathType Leaf
        }).Count -gt 0
        if ($hasAppSlot) {
            throw ("Refusing to run legacy agent-logger install.ps1 against new-footprint application root '$normalizedTarget' (contains application.json slots). " +
                'Manage new-footprint applications via worktree-manager/bootstrap instead of overwriting current-version.')
        }
    }
    if (-not $ExplicitInstallDir -and $profileRoot) {
        $selector = Join-Path $profileRoot '.copilot-extensions\install-footprint'
        $newAppRoot = Join-Path $profileRoot '.copilot-extensions\apps\agent-logger'
        if ((Test-Path -LiteralPath $selector -PathType Leaf) -and (Test-Path -LiteralPath $newAppRoot -PathType Container)) {
            try {
                $selItem = Get-Item -LiteralPath $selector -Force -ErrorAction Stop
                if (-not ($selItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $selItem.Length -le 64) {
                    $selText = [IO.File]::ReadAllText($selector, [Text.UTF8Encoding]::new($false, $true))
                    if ($selText -cmatch '^new(?:\r?\n)?\z') {
                        throw ("Refusing to run legacy agent-logger install.ps1 on a new-footprint host (install-footprint=new; active app root '$newAppRoot'). " +
                            'Manage new-footprint applications via worktree-manager/bootstrap (application.json __source-start reconciles Windows scheduling when windows_scheduled_task: enabled is set in config.yaml).')
                    }
                }
            } catch {
                if ($_.Exception.Message -like 'Refusing to run legacy agent-logger install.ps1*') { throw }
            }
        }
    }
}

# Staging itself writes installation state, so publication admission precedes it.
if ($Action -in @('install', 'update', 'stamp', 'provision')) {
    $guardRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($(if ($InstallDir) {
        $InstallDir
    } else { Join-Path $env:USERPROFILE '.agent-logger' }))
    Assert-NotNewFootprintTarget -TargetRoot $guardRoot -ExplicitInstallDir ([bool]$InstallDir)
    . (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')
    $publicationProject = if ($env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT -and (
        $env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE -or
        ($env:COPILOT_PLUGIN_INSTALL_STAGED -and
            (($PSScriptRoot -replace '\\', '/') -match '/\.install-stage/'))
    )) {
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT)
    } elseif ($env:COPILOT_PROJECT_DIR) {
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $env:COPILOT_PROJECT_DIR)
    } else { $ExecutionContext.SessionState.Path.CurrentFileSystemLocation.ProviderPath }
    $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT = $publicationProject
    $publicationRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($(if ($InstallDir) {
        $InstallDir
    } else { Join-Path $env:USERPROFILE '.agent-logger' }))
    if ($InstallDir) {
        $InstallDir = $publicationRoot
        $PSBoundParameters['InstallDir'] = $InstallDir
    }
    $publicationPayload = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
    $publicationSource = $publicationPayload
    if ($env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE -and $env:COPILOT_PLUGIN_STAGED_FROM -and
        (($PSScriptRoot -replace '\\', '/') -notmatch '/\.copilot/installed-plugins/')) {
        $publicationSource = $env:COPILOT_PLUGIN_STAGED_FROM
    }
    $publicationPython = $null
    $publicationCandidates = @()
    if ($BootstrapPython) {
        if (-not [IO.Path]::IsPathRooted($BootstrapPython) -or
            -not [IO.File]::Exists($BootstrapPython)) {
            throw 'BootstrapPython must be an existing absolute executable.'
        }
        $publicationCandidates += @{ Path = $BootstrapPython; Prefix = @() }
    } else {
        $support = Get-LoggerInstallerSupport
        $discoveredPython = Resolve-NativeBootstrapPython -MinimumMinor 10 -BootstrapDirectory $support
        if ($discoveredPython) {
            $publicationCandidates += @{ Path = $discoveredPython; Prefix = @() }
        }
    }
    foreach ($candidate in $publicationCandidates) {
        $probe = Invoke-Hidden -FilePath $candidate.Path -ArgList (@($candidate.Prefix) + @(
            '-I', '-B', '-c',
            'import json,sys; assert sys.version_info >= (3,10); print(json.dumps(sys.executable))'
        ))
        if ($LASTEXITCODE -ne 0) { continue }
        try { $resolved = $probe | ConvertFrom-Json -ErrorAction Stop } catch { continue }
        if ($resolved -is [string] -and [IO.Path]::IsPathRooted($resolved) -and
            [IO.File]::Exists($resolved)) {
            $publicationPython = $resolved
            break
        }
    }
    if ($BootstrapPython -and -not $publicationPython) {
        throw 'BootstrapPython must be a working Python 3.10+ executable.'
    }
    if ($publicationPython -and -not $env:COPILOT_EXTENSIONS_CONTEXT) {
        $publicationArgs = @(
            '-I', '-B', '-X', 'utf8', (Join-Path $PSScriptRoot 'command_binding.py'),
            '--payload-root', $publicationPayload, '--plugin-id', 'agent-logger',
            '--legacy-root', $publicationRoot, '--source-payload-root', $publicationSource,
            '--project-root', $publicationProject
        )
        if ($env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE) {
            $check = Invoke-Hidden -FilePath $publicationPython -ArgList (
                $publicationArgs + @('--check-lifecycle', '--lifecycle-operation', 'publish')
            )
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        } else {
            Remove-Item Env:COPILOT_PLUGIN_STAGED_FROM -ErrorAction SilentlyContinue
            $forward = @()
            foreach ($key in $PSBoundParameters.Keys) {
                $value = $PSBoundParameters[$key]
                if ($value -is [System.Management.Automation.SwitchParameter]) {
                    if ($value.IsPresent) { $forward += "-$key" }
                } else { $forward += @("-$key", [string]$value) }
            }
            if ($Action -eq 'stamp') { $publicationArgs += '--deferred-runtime' }
            Set-Location -LiteralPath $env:USERPROFILE
            [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
            $result = Invoke-Hidden -FilePath $publicationPython -ArgList (
                $publicationArgs + @('--run-lifecycle', '--', (Get-Process -Id $PID).Path,
                    '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath) + $forward
            )
            $publicationCode = $LASTEXITCODE
            if ($result) { [Console]::Out.Write($result) }
            exit $publicationCode
        }
    } elseif ($env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE) {
        throw 'Runtime publication refused: lifecycle custody requires an existing Python 3.10+ executable.'
    }
    if (-not $publicationPython -or $env:COPILOT_EXTENSIONS_CONTEXT) {
        $publicationHelper = Join-Path $PSScriptRoot 'installation-context\installation-context.ps1'
        if (-not [IO.File]::Exists($publicationHelper)) {
            throw 'Runtime publication refused: installation helper is unavailable.'
        }
        $nativePublicationPayload = $publicationPayload
        if ($env:COPILOT_PLUGIN_INSTALL_STAGED -and $env:COPILOT_PLUGIN_STAGED_FROM -and
            (($PSScriptRoot -replace '\\', '/') -notmatch '/\.copilot/installed-plugins/')) {
            $nativePublicationPayload = $env:COPILOT_PLUGIN_STAGED_FROM
        }
        $publicationJson = @(& $publicationHelper -Action probe-plugin-publication `
            -PayloadRoot $nativePublicationPayload -PluginId agent-logger `
            -LegacyRoot $publicationRoot -ProjectRoot $publicationProject)
        $publicationCode = $LASTEXITCODE
        try {
            $publication = ($publicationJson -join "`n") | ConvertFrom-Json -ErrorAction Stop
        } catch {
            throw 'Runtime publication refused: installation helper returned an invalid decision.'
        }
        $publicationActualRoot = if ($env:COPILOT_EXTENSIONS_CONTEXT) {
            [string]$publication.runtimeRoot
        } else { [string]$publication.legacy.root }
        if ($publicationCode -ne 0 -or
            $publication.deployment.allowPluginPublication -isnot [bool] -or
            -not $publication.deployment.allowPluginPublication -or
            -not [IO.Path]::IsPathRooted($publicationActualRoot) -or
            [string]$publication.deployment.path -cne
                (Join-Path $publicationActualRoot 'runtime-deployment.json') -or
            ($env:COPILOT_EXTENSIONS_CONTEXT -and
                $publicationActualRoot -cne $publicationRoot)) {
            throw ("Runtime publication refused: " + ($publicationJson -join ' ') +
                ' Use explicit installation management to install or repair this runtime.')
        }
        if ($InstallDir) {
            $InstallDir = $publicationActualRoot
            $PSBoundParameters['InstallDir'] = $InstallDir
        }
        $publicationSource = $nativePublicationPayload
    }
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

if (-not $BootstrapPython -and $Action -in @('install', 'update', 'provision')) {
    Initialize-LoggerBootstrap -Operation Prepare
}

# Serialize the complete mutating installer. The session-start reconciler and
# agent-worktrees universal reconciler may discover the same version drift at
# once; this process-held, exclusive file handle makes those paths converge
# instead of mutating runtime slots and deployment metadata concurrently.
$script:InstallLockStream = $null
$script:SkipPackageInstall = $false
$script:SkipStamp = $false
function ConvertTo-AgentLoggerVersionKey {
    param([string]$Value)
    if (-not $Value) { return $null }
    $pattern = '^(\d+)\.(\d+)\.(\d+)(?:[.-]dev(\d+))?(?:\+[A-Za-z0-9][A-Za-z0-9._-]*)?$'
    if ($Value -notmatch $pattern) {
        $py = Get-BootstrapPython
        if (-not $py) { return $null }
        $project = 'import sys; sys.path.insert(0, sys.argv[1]); import versioned_runtime as runtime; print(runtime.package_version(sys.argv[2]))'
        $nativeError = ''
        $projected = Invoke-Hidden -FilePath $py -ArgList @(
            '-I', '-S', '-B', '-c', $project, $ScriptDir, $Value
        ) -ErrorOutput ([ref]$nativeError) -StreamErrorOutput
        if ($LASTEXITCODE -ne 0) {
            throw "Logger runtime version projection failed (exit ${LASTEXITCODE}): $nativeError"
        }
        $Value = $projected.Trim()
        if ($Value -notmatch $pattern) { return $null }
    }
    $build = if ($Matches[4]) { [int]$Matches[4] } else { [int]::MaxValue }
    return [Version]::new(
        [int]$Matches[1],
        [int]$Matches[2],
        [int]$Matches[3],
        $build
    )
}
function Enter-LoggerInstallLock {
    $lockRoot = $InstallDir
    New-Item -ItemType Directory -Force -Path $lockRoot | Out-Null
    $lockPath = Join-Path $lockRoot '.install.lock'
    $lockContended = $false
    $deadline = [DateTime]::UtcNow.AddMinutes(5)
    while (-not $script:InstallLockStream -and [DateTime]::UtcNow -lt $deadline) {
        try {
            $script:InstallLockStream = [System.IO.File]::Open(
                $lockPath,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
        } catch [System.IO.IOException] {
            $lockContended = $true
            Start-Sleep -Milliseconds 250
        }
    }
    if (-not $script:InstallLockStream) {
        throw "Timed out waiting for the agent-logger install lock: $lockPath"
    }
    # After every lock acquisition, reject stale payloads against the completed
    # active generation. Contention is only needed to collapse equal-version
    # duplicate work; a delayed older process may never observe contention.
    if ($Action -in @('install', 'update', 'provision', 'stamp')) {
        Assert-SourceRuntime
        if ($script:SourceRuntimeIdentity) { return }
        $desired = $SrcVersion
        $desiredKey = ConvertTo-AgentLoggerVersionKey $desired
        if (-not $desiredKey) { throw "Invalid agent-logger payload version: $desired" }
        $manifestPath = Join-Path $lockRoot 'deploy-manifest.json'
        $currentPath = Join-Path $lockRoot 'current-version'
        $stampedPath = Join-Path $lockRoot 'stamped-version'
        $deployed = ''
        if (Test-Path $manifestPath) {
            try {
                $deployed = '' + (Get-Content $manifestPath -Raw | ConvertFrom-Json).source.version
            } catch {
                Write-Warning "Ignoring unreadable agent-logger deployment manifest: $($_.Exception.Message)"
            }
        }
        $current = if (Test-Path $currentPath) {
            ('' + (Get-Content $currentPath -Raw)).Trim()
        } else { '' }
        $stamped = if (Test-Path $stampedPath) {
            ('' + (Get-Content $stampedPath -Raw)).Trim()
        } else { '' }
        $currentComplete = Join-Path $lockRoot "versions\$current\.install-complete.json"
        $stampSnapshot = Join-Path $lockRoot "snapshots\$stamped"
        $currentKey = ConvertTo-AgentLoggerVersionKey $current
        $stampedKey = ConvertTo-AgentLoggerVersionKey $stamped
        if ($current -and (Test-Path $currentComplete) -and -not $currentKey) {
            throw "Invalid completed agent-logger runtime version: $current"
        }
        if ($stamped -and (Test-Path $stampSnapshot) -and -not $stampedKey) {
            throw "Invalid stamped agent-logger payload version: $stamped"
        }
        if ($Action -in @('install', 'update', 'provision')) {
            $newerActive = $currentKey -and $currentKey -gt $desiredKey
            $duplicateAfterWait = $lockContended -and $current -eq $desired -and $deployed -eq $current
            if ($current -and (Test-Path $currentComplete) -and ($newerActive -or $duplicateAfterWait)) {
                $script:SkipPackageInstall = $true
            }
            if (
                -not $script:SkipPackageInstall -and
                $stampedKey -and
                (Test-Path $stampSnapshot) -and
                $stampedKey -gt $desiredKey
            ) {
                throw "Refusing stale agent-logger $Action payload $desired; stamped payload $stamped is newer."
            }
        } elseif ($Action -eq 'stamp') {
            $candidates = @(
                @{ Version = $current; Key = $currentKey; Path = $currentComplete },
                @{ Version = $stamped; Key = $stampedKey; Path = $stampSnapshot }
            )
            foreach ($candidate in $candidates) {
                if (-not $candidate.Version -or -not (Test-Path $candidate.Path)) { continue }
                $newer = $candidate.Key -gt $desiredKey
                $duplicateAfterWait = $lockContended -and $candidate.Version -eq $desired
                if ($newer -or $duplicateAfterWait) {
                    $script:SkipStamp = $true
                    break
                }
            }
        }
    }
}

# #935: bound uv's per-request network wait so a hung index/download degrades to
# "failed + retryable" rather than wedging the install; the self-stage watchdog
# is the authoritative TOTAL bound, this just shortens single-request stalls.
if (-not $env:UV_HTTP_TIMEOUT) { $env:UV_HTTP_TIMEOUT = '60' }


function Write-Ok      { param([string]$m) Write-Host "  [OK]   $m" -ForegroundColor Green }
function Write-Changed { param([string]$m) Write-Host "  [->]   $m" -ForegroundColor Yellow }
function Write-Warn2   { param([string]$m) Write-Host "  [WARN] $m" -ForegroundColor Yellow }
function Write-Step    { param([string]$m) Write-Host "  ...    $m" }
function Write-Warn    { param([string]$m) Write-Host "  [WARN] $m" -ForegroundColor Yellow }
function Write-Fail    { param([string]$m) Write-Host "  [FAIL] $m" -ForegroundColor Red }

. (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine\installer-engine.ps1')

function Ensure-UvIndex {
    param([Parameter(Mandatory)][string]$UvCommand)
    if ($env:UV_DEFAULT_INDEX -or $env:UV_INDEX_URL) { return }
    $helper = Join-Path (Get-LoggerInstallerSupport) 'installer_pip_index.py'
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
    $readerArguments = @('-I', '-B', '-X', 'utf8', $helper, '--uv', $UvCommand, '--json')
    if ($sitePrefix) { $readerArguments += @('--site-prefix', $sitePrefix) }
    $result = Invoke-NativeCapture { & $python @readerArguments }
    if ($result.ExitCode -ne 0) { throw "Package index configuration reader failed: $($result.Output)" }
    $idx = if ($result.Output) { $result.Output | ConvertFrom-Json } else { '' }
    if ($idx) {
        $env:UV_DEFAULT_INDEX = $idx
        Write-Changed 'uv index derived from pip config (governed-feed bridge)'
    }
}

function New-LoggerApplicationVenv {
    $support = Get-LoggerInstallerSupport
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

$InstallDir = if ($InstallDir) { $InstallDir } else { Join-Path $env:USERPROFILE '.agent-logger' }
if ($Action -eq 'uninstall' -and ($InstallDir -split '[\\/]' -contains '..')) {
    throw 'Logger uninstall requires a root without parent-traversal components'
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
if ($InstallDir.Length -gt [IO.Path]::GetPathRoot($InstallDir).Length) {
    $InstallDir = $InstallDir.TrimEnd([char[]]'/\')
}
$legacyInstallDir = [IO.Path]::GetFullPath((Join-Path $env:USERPROFILE '.agent-logger')).TrimEnd([char[]]'/\')
$publishGlobalBinstubs = [StringComparer]::OrdinalIgnoreCase.Equals(
    $InstallDir,
    $legacyInstallDir
)
$serviceSuffix = if ($publishGlobalBinstubs) {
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
$env:AGENT_LOGGER_HOME = $InstallDir
$VenvDir    = Join-Path $InstallDir '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
# pythonw.exe is the GUI-subsystem (windowless) Python host. Running the
# scheduled sync under it -- rather than console python.exe -- stops the
# engine's own console window from flashing on each 4-hourly run. The engine's
# rsync/ssh children are kept windowless separately via CREATE_NO_WINDOW.
$VenvPythonw = Join-Path $VenvDir 'Scripts\pythonw.exe'
$LocalBin   = Join-Path $env:USERPROFILE '.local\bin'
$ScriptDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir  = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$TaskName   = if ($publishGlobalBinstubs) {
    'Agent Logger Session Sync'
} else {
    "Agent Logger Session Sync - $serviceSuffix"
}
$TaskLauncher = Join-Path (Join-Path $InstallDir 'bin') 'session-sync-task.ps1'
. (Join-Path $PSScriptRoot 'windows-scheduled-task.ps1')
if ($Action -eq 'task-retire') {
    Remove-LoggerScheduledTaskOnly
    Write-Ok 'task-only retirement complete; runtime and session state retained'
    return
}
$BinstubPs1 = Join-Path $LocalBin 'session-sync.ps1'
$BinstubCmd = Join-Path $LocalBin 'session-sync.cmd'
# Every CLI name deployed as a binstub (.ps1 primary + .cmd fallback), each
# launching the venv's signed python via `-m <module>`. Kept in one list so
# Write-Binstubs (install) and the uninstall sweep stay in sync. The segmenter
# tools (collate-session, read-session-digest, prepare-session-log) are included
# so the log-session skill and the session-log-writer agent resolve them on PATH
# -- rather than assuming a console-script trampoline that this installer strips
# (SAC/CodeIntegrity-3077) and never replaces.
$BinstubNames = @('session-sync', 'agent-logger', 'collate-session', 'read-session-digest', 'prepare-session-log', 'ramp-up-session')

# === install-contract:v3 versioned-venv (agent-logger: .venv-as-junction) ===
# Immutable per-version runtime (#581). Build the venv into versions/<version> and
# make the historical `.venv` path a junction into it, so the binstubs and the
# scheduled sync task (which launches the windowless pythonw.exe) resolve through
# the link unchanged. LinkDir/LinkPython/LinkPythonw are the stable `.venv` paths;
# VenvDir/VenvPython(w) are the versions/<v> slot (build + health-gate). ALWAYS
# versioned -- the env opt-out (COPILOT_EXT_NO_VERSIONED / AGENT_LOGGER_VERSIONED)
# and the legacy in-place fork are retired; the code below reads neither var.
# scripts/versioned_runtime.py owns the swap + migration + gc.
$LinkDir          = $VenvDir
$LinkPython       = $VenvPython
$LinkPythonw      = $VenvPythonw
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
        $VenvPython  = Join-Path $VenvDir 'Scripts\python.exe'
        $VenvPythonw = Join-Path $VenvDir 'Scripts\pythonw.exe'
        $LinkDir = $VenvDir
        $LinkPython = $VenvPython
        $LinkPythonw = $VenvPythonw
    }
}

function Test-LoggerRuntimeHealthy {
    $nativeError = ''
    [void](Invoke-Hidden -FilePath $VenvPython -ArgList @('-I', '-m', 'agent_logger', '--help') -ErrorOutput ([ref]$nativeError))
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Isolated agent_logger CLI health probe failed: $nativeError"
        return $false
    }
    return $true
}

function Invoke-VersionedActivate {
    <# Health-gate the freshly-built slot, swap the stable `.venv` junction onto it,
       then gc old slots keeping current + previous-good. First migration: the
       periodic sync task's pythonw may briefly hold a legacy real `.venv`, so stop
       the task before the rename-aside (best-effort). Returns $false on failure.
       No-op ($true) in legacy mode. #>
    Assert-SourceRuntime
    if ($script:SourceRuntimeIdentity) { Publish-SourceSnapshot | Out-Null }
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { return $true }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path $VenvPython) { $VenvPython } else { $LinkPython }
    if (-not (Test-Path $py)) {
        Write-Fail "Runtime slot interpreter is unavailable: $VenvPython"
        return $false
    }
    if (-not (Test-LoggerRuntimeHealthy)) {
        Write-Fail "Fresh runtime slot failed its health gate (versions/$SrcVersion) -- not activating"
        return $false
    }
    Assert-SourceRuntime
    Deploy-ResolverHelpers
    Assert-SourceRuntime
    if (-not (Invoke-VersionedMarkComplete)) { return $false }
    Assert-SourceRuntime
    if ((Test-Path $LinkDir) -and -not ((Get-Item $LinkDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null } catch {}
    }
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

# agent-logger ships console scripts that do not match agent-*.exe (session-sync,
# collate-session, read-session-digest, prepare-session-log). They are likewise
# unsigned, never launched (binstubs use python -m), and SAC-blocked, so sweep
# them too. The shared block above stays byte-identical; this is an additive,
# plugin-specific cleanup.
function Remove-LoggerTrampolines {
    param([Parameter(Mandatory)][string]$VenvDir)
    if ($env:OS -ne 'Windows_NT') { return }
    $scriptsDir = Join-Path $VenvDir 'Scripts'
    if (-not (Test-Path $scriptsDir)) { return }
    foreach ($n in @('session-sync', 'collate-session', 'read-session-digest', 'prepare-session-log', 'ramp-up-session')) {
        $exe = Join-Path $scriptsDir "$n.exe"
        if (Test-Path $exe) {
            try { Remove-Item $exe -Force -ErrorAction Stop }
            catch { try { Rename-Item $exe "$exe.old-$(Get-Date -Format yyyyMMddHHmmss)" -ErrorAction Stop } catch {} }
        }
    }
    Get-ChildItem (Join-Path $scriptsDir '*.exe.old-*') -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue }
}

function Get-GitInfo {
    param([string]$Path)
    try {
        $commit = git -C $Path rev-parse --short HEAD 2>$null
        $branch = git -C $Path rev-parse --abbrev-ref HEAD 2>$null
        $dirty = $false
        $dirtyOut = git -C $Path status --porcelain 2>$null
        if ($dirtyOut) { $dirty = $true }
        return @{
            commit = $(if ($commit) { $commit } else { 'unknown' })
            branch = $(if ($branch) { $branch } else { 'unknown' })
            dirty  = $dirty
        }
    } catch {
        return @{ commit = 'unknown'; branch = 'unknown'; dirty = $false }
    }
}

# === install-contract:v3 source-kind -- keep byte-identical across plugins ===
# A runtime footprint's source is inferred from where the installer runs.
# Vendored under the Copilot CLI installed-plugins dir => marketplace;
# anything else (a git checkout) => local. `update` re-installs from whatever
# the recorded footprint is, because the same installer is invoked from the
# same place.
# === install-contract:v4 marker/toss helpers (#935) ===
function Get-BootstrapPython {
    if ($WheelProfile) { return $WheelPython }
    # Keep publication, construction and command ownership on the admitted
    # interpreter rather than reselecting an unsupported launcher default.
    $admitted = Get-Variable publicationPython -Scope Script -ValueOnly -ErrorAction SilentlyContinue
    if ($admitted) { return $admitted }
    if (-not $script:LoggerInstallerSelection) { Initialize-LoggerBootstrap -Operation Inspect }
    return $script:LoggerInstallerSelection.Python
}

function Get-PayloadHash {
    if ($NativeWheelSelection) {
        return (Get-NativeWheelSelection -Python $WheelPython `
            -Helper (Join-Path $PSScriptRoot 'install_source.py') -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-logger' `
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

function Invoke-VersionedSlotClean {
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (Invoke-Hidden -FilePath $py -ArgList @('-I', $vr, '--root', $InstallDir, 'construction-shell', '--shell', 'ps1') | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $wheelOptions = Get-NativeWheelConstructionOptions -Profile $WheelProfile `
        -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-logger' `
        -Uv $WheelUv -HealthModule 'agent_logger'
    $script:RuntimeConstructionReuse = Start-RuntimeConstruction `
        -Python $py -Helper $vr -Root $InstallDir -Version $SrcVersion `
        -PayloadHash (Get-PayloadHash) -LinkName (Split-Path -Leaf $LinkDir) @wheelOptions
    if ($NativeWheelSelection) {
        Set-NativeWheelRuntimeVersion -Root $InstallDir -Version $script:RuntimeConstructionSession.Version
        $script:VenvPythonw = Join-Path $VenvDir 'Scripts\pythonw.exe'
        $script:LinkPythonw = $script:VenvPythonw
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
    Complete-RuntimeConstruction -PayloadHash $actualHash -RetainHelpers:([bool]$NativeWheelSelection)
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

function Resolve-SnapshotInstallerEngineSource {
    param([Parameter(Mandatory)][ValidateSet('ps1', 'sh')][string]$Ext)
    $localEngine = Join-Path $PSScriptRoot ("installer-engine.$Ext")
    if (Test-Path -LiteralPath $localEngine) { return $localEngine }
    return Join-Path (Join-Path $PSScriptRoot '..\..\..\libs\installer-engine') ("installer-engine.$Ext")
}

function Materialize-SnapshotLibs {
    param([Parameter(Mandatory)][string]$SnapshotDir, [switch]$PayloadCopied)
    $libsDir = Join-Path $SnapshotDir 'libs'
    if (-not (Test-Path $libsDir)) { New-Item -ItemType Directory -Path $libsDir -Force | Out-Null }
    $libraries = [ordered]@{
        'agent-configuration-layers' = 'configuration-layers'
        'agent-config-migrate' = 'config-migrate'
        'agent-procutil' = 'agent-procutil'
        'agent-zdd' = 'zdd'
        'agent-dropin-registry' = 'dropin-registry'
        'agent-plugin-resolve' = 'plugin-resolve'
        'agent-plugin-activation' = 'plugin-activation'
        'agent-single-instance-lease' = 'single-instance-lease'
        'agent-update-driver' = 'update-driver'
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $project = Join-Path $SnapshotDir 'pyproject.toml'
    $text = [IO.File]::ReadAllText($project)
    foreach ($entry in $libraries.GetEnumerator()) {
        $lib = $entry.Value
        $source = Join-Path $PluginDir "libs\$lib"
        $payloadLibrary = Test-Path -LiteralPath (Join-Path $source 'pyproject.toml')
        if (-not $payloadLibrary) {
            $source = Join-Path $PluginDir "..\..\libs\$lib"
        }
        if (-not (Test-Path (Join-Path $source 'pyproject.toml'))) { continue }
        $destination = Join-Path $libsDir $lib
        if ([System.IO.Path]::GetFullPath($source) -eq [System.IO.Path]::GetFullPath($destination)) {
            continue
        }
        if (-not ($PayloadCopied -and $payloadLibrary -and
                (Test-Path -LiteralPath (Join-Path $destination 'pyproject.toml')))) {
            if (Test-Path -LiteralPath $destination) {
                Remove-Item -LiteralPath $destination -Recurse -Force -ErrorAction Stop
            }
            Copy-InstallerStageDirectory -Source $source -Destination $destination
        }
        $oldLine = '{0} = {{ path = "../../libs/{1}", editable = true }}' -f $entry.Key, $lib
        $newLine = '{0} = {{ path = "libs/{1}" }}' -f $entry.Key, $lib
        $text = $text.Replace($oldLine, $newLine)
        $nestedProject = Join-Path $destination 'pyproject.toml'
        $nestedText = [IO.File]::ReadAllText($nestedProject).Replace(', editable = true }', ' }')
        [IO.File]::WriteAllText($nestedProject, $nestedText, $utf8NoBom)
    }
    [IO.File]::WriteAllText($project, $text, $utf8NoBom)
}

function Materialize-SnapshotInstallerEngine {
    param([Parameter(Mandatory)][string]$SnapshotDir)
    $scriptsDir = Join-Path $SnapshotDir 'scripts'
    if (-not (Test-Path $scriptsDir)) { New-Item -ItemType Directory -Path $scriptsDir -Force | Out-Null }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($name in @('installer-engine.ps1', 'installer-engine.sh')) {
        $ext = [System.IO.Path]::GetExtension($name).TrimStart('.')
        $source = Resolve-SnapshotInstallerEngineSource -Ext $ext
        $destination = Join-Path $scriptsDir $name
        if ([System.IO.Path]::GetFullPath($source) -ne [System.IO.Path]::GetFullPath($destination)) {
            Copy-Item -LiteralPath $source -Destination $destination -Force
        }
    }
    $engineDirectory = Split-Path -Parent (Resolve-SnapshotInstallerEngineSource -Ext sh)
    foreach ($name in @(
        'installer_pip_index.py', 'installer_dependency_policy.py', 'installer_dependency_config.py',
        'installer_dependency_arguments.py', 'installer_retained_content.py',
        'bootstrap-uv.sh', 'bootstrap-uv.ps1', 'installer-instance-python-version.txt',
        'native_owned.sh', 'native_capture.sh', 'bootstrap-capture.ps1', 'bootstrap-capture.exe'
    )) {
        $source = Join-Path $PSScriptRoot $name
        if (-not [IO.File]::Exists($source)) {
            $source = if ($name -in @('native_owned.sh', 'native_capture.sh')) {
                Join-Path $PSScriptRoot "../../../libs/agent-procutil/src/agent_procutil/$name"
            } else { Join-Path $engineDirectory $name }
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

function Test-SnapshotRequiresMaterializedEngine {
    param([Parameter(Mandatory)][string]$SnapshotDir)
    $installSh = Join-Path $SnapshotDir 'scripts\install.sh'
    if (Test-Path -LiteralPath $installSh) {
        $shText = Get-Content -LiteralPath $installSh -Raw
        if (
            $shText.Contains('. "$SCRIPT_DIR/installer-engine.sh"') -or
            $shText.Contains('. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"')
        ) {
            return $true
        }
    }
    $installPs1 = Join-Path $SnapshotDir 'scripts\install.ps1'
    if (Test-Path -LiteralPath $installPs1) {
        $ps1Text = Get-Content -LiteralPath $installPs1 -Raw
        if (
            $ps1Text.Contains('. (Join-Path $PSScriptRoot ''installer-engine.ps1'')') -or
            $ps1Text.Contains('. (Join-Path $PSScriptRoot ''..\..\..\libs\installer-engine\installer-engine.ps1'')')
        ) {
            return $true
        }
    }
    return $false
}

function Publish-SnapshotSource {
    param([string]$SnapshotDir)
    Publish-LegacySnapshotSource -SnapshotDir $SnapshotDir -HelperDirectory $ScriptDir `
        -PayloadRoot $publicationSource -PluginId agent-logger -RuntimeRoot $InstallDir `
        -ProjectRoot $publicationProject
}

function Publish-PayloadSnapshot {
    <# Publish one immutable payload snapshot and atomically point payload-dir
       and stamped-version at it. Existing complete same-version snapshots are
       reused, never removed beneath a running compatibility wrapper. #>
    Assert-SourceRuntime
    foreach ($dir in @($InstallDir, (Join-Path $InstallDir 'snapshots'))) {
        if (-not (Test-Path $dir)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
        }
    }
    $snapDir = Join-Path (Join-Path $InstallDir 'snapshots') $SrcVersion
    if ($script:SourceRuntimeIdentity) {
        $snapDir = Publish-SourceSnapshot
        Publish-SnapshotSource -SnapshotDir $snapDir
        $py = Get-BootstrapPython
        if (-not $py) { throw 'Source redirect publication requires a bootstrap Python interpreter' }
        Prepare-SourceManifestContext
        Assert-SourceRuntime
        $nativeError = ''
        $result = Invoke-Hidden -FilePath $py -ArgList @(
            '-I', '-B', (Join-Path $ScriptDir 'versioned_runtime.py'),
            '--root', $InstallDir, 'publish-redirects',
            '--payload-dir', $snapDir, '--version', $SrcVersion,
            '--expected-source-identity', $script:SourceRuntimeIdentity
        ) -ErrorOutput ([ref]$nativeError)
        if ($LASTEXITCODE -ne 0) {
            throw "Source redirect publication failed (exit ${LASTEXITCODE}): $result$nativeError"
        }
        $script:SourceRuntimeSnapshot = $snapDir
        Write-Ok "Snapshot: $snapDir"
        return $snapDir
    } elseif (Test-Path $snapDir) {
        $complete = (Test-Path (Join-Path $snapDir 'plugin.json')) -and
            (Test-Path (Join-Path $snapDir 'bin\agent-logger.ps1'))
        if ($complete -and (Test-SnapshotRequiresMaterializedEngine -SnapshotDir $snapDir)) {
            $complete = (Test-Path (Join-Path $snapDir 'scripts\installer-engine.ps1')) -and
                (Test-Path (Join-Path $snapDir 'scripts\installer-engine.sh'))
        }
        if (-not $complete) {
            throw "Existing agent-logger snapshot is incomplete; refusing replacement: $snapDir"
        }
        Publish-SnapshotSource -SnapshotDir $snapDir
    } else {
        $snapTmp = "$snapDir.tmp-$PID"
        if (Test-Path $snapTmp) {
            Remove-Item $snapTmp -Recurse -Force -ErrorAction Stop
        }
        New-Item -ItemType Directory -Path $snapTmp -ErrorAction Stop | Out-Null
        $exclude = @(
            '.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist',
            '.pytest_cache', '.mypy_cache', 'tests'
        )
        Get-ChildItem -LiteralPath $PluginDir -Force |
            Where-Object { $exclude -notcontains $_.Name } |
            ForEach-Object {
                $destination = Join-Path $snapTmp $_.Name
                if ($_.PSIsContainer) {
                    Copy-InstallerStageDirectory -Source $_.FullName -Destination $destination
                } else {
                    Copy-Item -LiteralPath $_.FullName -Destination $destination -Force
                }
            }
        Materialize-SnapshotLibs -SnapshotDir $snapTmp -PayloadCopied
        Materialize-SnapshotInstallerEngine -SnapshotDir $snapTmp
        Publish-SnapshotSource -SnapshotDir $snapTmp
        Move-Item -LiteralPath $snapTmp -Destination $snapDir
    }

    Assert-SourceRuntime
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($name in @('payload-dir', 'stamped-version')) {
        $path = Join-Path $InstallDir $name
        if (Test-Path -LiteralPath $path) {
            $item = Get-Item -LiteralPath $path -Force
            if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Source redirect must be an ordinary file: $path"
            }
        }
        $staging = "$path.tmp-$PID"
        if (Test-Path -LiteralPath $staging) {
            $item = Get-Item -LiteralPath $staging -Force
            if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Snapshot redirect staging is not a regular file path: $staging"
            }
        }
    }
    foreach ($marker in @{
        'payload-dir'     = $snapDir
        'stamped-version' = $SrcVersion
    }.GetEnumerator()) {
        $path = Join-Path $InstallDir $marker.Key
        $tmp = "$path.tmp-$PID"
        [System.IO.File]::WriteAllText($tmp, [string]$marker.Value, $utf8NoBom)
        if ([IO.File]::Exists($path)) {
            [IO.File]::Replace($tmp, $path, [NullString]::Value)
        } else {
            [IO.File]::Move($tmp, $path)
        }
    }
    Write-Ok "Snapshot: $snapDir"
    return $snapDir
}

function Write-Binstubs {
    <# Compatibility alias retained for the install flow. Every auxiliary
       command delegates to its owning payload shim, so first-use provisioning
       and later updates preserve one attributable launch model. #>
    param([Parameter(Mandatory)][string]$PythonExe)
    Deploy-AuxiliaryCompatibilityBinstubs
}

function Deploy-ResolverHelpers {
    $binDir = Join-Path $InstallDir 'bin'
    $required = @('resolve-runtime.ps1', 'resolve-runtime.sh', 'versioned_runtime.py', 'versioned_runtime_source.py', 'versioned_runtime_publication.py', 'versioned_runtime_leases.py', 'versioned_runtime_construction.py')
    foreach ($r in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $r) -PathType Leaf)) {
            throw "Required Logger runtime helper is unavailable: $r"
        }
        if ([IO.Directory]::Exists((Join-Path $binDir $r))) {
            throw "Logger runtime helper destination is a directory: $r"
        }
    }
    if (-not (Test-Path $binDir)) { New-Item -ItemType Directory -Path $binDir -Force -ErrorAction Stop | Out-Null }
    foreach ($r in $required) {
        $rSrc = Join-Path $PSScriptRoot $r
        $temporary = Join-Path $binDir ('.' + $r + '.' + [Guid]::NewGuid().ToString('N'))
        try {
            Copy-Item -LiteralPath $rSrc -Destination $temporary -Force -ErrorAction Stop
            if ([IO.Directory]::Exists($temporary) -or -not [IO.File]::Exists($temporary)) {
                throw "Logger runtime helper staging is not a regular file: $temporary"
            }
            $destination = Join-Path $binDir $r
            if ([IO.File]::Exists($destination)) {
                [IO.File]::Replace($temporary, $destination, [NullString]::Value)
            } else {
                [IO.File]::Move($temporary, $destination)
            }
        } catch {
            [Console]::Error.WriteLine("Logger runtime helper publication failed (${r}): $($_.Exception.Message)")
            throw
        } finally {
            if ([IO.File]::Exists($temporary) -and -not [IO.Directory]::Exists($temporary)) {
                Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

function Get-ConfigRepoRegistrationPath {
    # Optionally discover a facility-designated multi-machine config repo via
    # the agent-worktrees registry, if this machine has one adopted -- so
    # the scheduled task (with no useful working directory of its own)
    # still discovers that repo's schema v3 sync.local_path declaration.
    # Which repo (if any) is left to machine-local installer configuration
    # (config_repo: <name> in $InstallDir\config.yaml) rather than a
    # hardcoded name -- this is a generic, publicly-distributed plugin and
    # must not assume any specific private repo. AGENT_LOGGER_REPO_CONFIG's
    # explicit-file path still goes through the same registered-project +
    # default-branch trust gate as normal discovery (see
    # agent_logger.repo_trust) -- this only tells it WHERE to look, never
    # bypasses WHETHER to trust it. No config_repo set, agent-worktrees
    # absent, or the named repo not adopted here: silently a no-op (today's
    # behavior, unaffected).
    try {
        $configYaml = Join-Path $InstallDir 'config.yaml'
        if (-not (Test-Path -LiteralPath $configYaml)) { return $null }
        if (-not (Test-Path -LiteralPath $VenvPython)) { return $null }
        # Parsed with real YAML semantics (the venv's own pyyaml, the same
        # library agent_logger.config uses) rather than a line-oriented
        # regex -- a bare regex mishandles a trailing "# comment" or a
        # quoted scalar containing '#'/'"', silently yielding the wrong (or
        # no) repo name. '-I' (isolated mode) keeps `import yaml` tied to
        # the venv's own installed package: without it, a same-named
        # yaml.py/yaml/ reachable from this installer's current directory
        # could shadow the real dependency and execute arbitrary code
        # during installation.
        $pyScript = @'
import sys
try:
    import yaml
except ImportError:
    sys.exit(0)
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
except Exception:
    sys.exit(0)
value = data.get("config_repo") if isinstance(data, dict) else None
if isinstance(value, str) and value.strip():
    print(value.strip())
'@
        $repoName = $null
        try {
            $repoName = ($pyScript | & $VenvPython '-I' '-' $configYaml 2>$null | Select-Object -First 1)
        } catch {
            $repoName = $null
        }
        if (-not $repoName) { return $null }
        if (-not (Get-Command agent-worktrees -ErrorAction SilentlyContinue)) { return $null }
        $dir = (& agent-worktrees repos find $repoName 2>$null | Select-Object -First 1)
        if (-not $dir) { return $null }
        # `repos find` also resolves `reference`-class registrations, which
        # are not guaranteed to be a git checkout at all -- so this
        # discovery MUST NOT wire the result into the scheduled launcher
        # unless it passes the same registered-project + default-branch
        # trust decision normal (CWD-based) discovery applies. Deferring
        # entirely to find_repo_config()'s own runtime trust check would
        # still be *safe* (it re-derives this same verdict from the env
        # var at consumption time), but embedding an untrusted path here
        # regardless is needless exposure this installer can avoid
        # outright by checking first.
        #
        # A single isolated python invocation both canonicalizes and
        # checks trust, printing the resolved directory on success:
        #   - Path.resolve() canonicalizes physically (follows symlinks
        #     all the way through), unlike Resolve-Path (which normalizes
        #     '..'/'.' but does not follow a reparse point) -- a symlinked
        #     checkout's LOGICAL path embedded here would otherwise be
        #     rejected outright by find_repo_config()'s symlink-ancestor
        #     check, silently dropping repo config that normal
        #     (physically-resolving) discovery honors.
        #   - '-I' (isolated mode) keeps this security decision tied to
        #     the INSTALLED package: without it, an ambient PYTHONPATH or
        #     a same-named agent_logger package reachable from the
        #     installer's current directory could shadow the real
        #     repo_trust module and forge a trusted verdict.
        $pyTrustScript = @'
import sys
from pathlib import Path
try:
    from agent_logger.repo_trust import repo_config_is_trusted
except Exception:
    sys.exit(1)
root = Path(sys.argv[1]).resolve()
if repo_config_is_trusted(root):
    print(root)
    sys.exit(0)
sys.exit(1)
'@
        $trusted = $false
        try {
            $resolvedDir = ($pyTrustScript | & $VenvPython '-I' '-' $dir 2>$null)
            $probeExitCode = $LASTEXITCODE
            if ($resolvedDir -is [System.Array]) { $resolvedDir = $resolvedDir[0] }
            $trusted = ($probeExitCode -eq 0) -and $resolvedDir
        } catch {
            $trusted = $false
        }
        if (-not $trusted) { return $null }
        $dir = $resolvedDir
        # Mirrors agent_logger.config.REPO_CONFIG_FILENAMES's alias set and
        # precedence order -- a config repo may use any of these filenames,
        # not just the root .agent-logger.yaml. A candidate whose leaf (or,
        # for the .config/ aliases, whose .config ancestor) is a
        # symlink/reparse point is skipped in favor of the next alias,
        # mirroring find_repo_config()'s own symlink rejection exactly --
        # selecting a symlinked candidate here would embed a path the real
        # loader immediately rejects outright, instead of falling through
        # to a valid lower-priority alias the way normal discovery does.
        foreach ($candidate in @(
            '.agent-logger.yaml',
            '.agent-logger.yml',
            '.config/agent-logger.yaml',
            '.config/agent-logger.yml'
        )) {
            $configPath = Join-Path $dir $candidate
            if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { continue }
            if ((Get-Item -LiteralPath $configPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                continue
            }
            $ancestorDir = Split-Path -Parent $candidate
            if ($ancestorDir) {
                $ancestorPath = Join-Path $dir $ancestorDir
                if ((Get-Item -LiteralPath $ancestorPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    continue
                }
            }
            # Returned alongside the config path: AGENT_WORKTREES_REPOS_YAML
            # (if the installer's own process has it set) so the caller can
            # carry forward WHICH registry file to re-check against --
            # never a trust bypass. The scheduled task's process doesn't
            # inherit the installer's own env, so without this a non-default
            # registry location would make the runtime
            # repo_config_is_trusted() re-check (still driven by the LIVE
            # git remotes/default branch, never skipped) look in the wrong
            # place and reject a genuinely registered repo. The default
            # registry location needs no propagation -- both processes read
            # the same well-known on-disk path already.
            return [PSCustomObject]@{
                ConfigPath = $configPath
                ReposYaml = $env:AGENT_WORKTREES_REPOS_YAML
            }
        }
        return $null
    } catch {
        return $null
    }
}

function Write-SyncTaskLauncher {
    . (Join-Path $ScriptDir 'logger-sync-publication.ps1')
    $launcherDir = Split-Path -Parent $TaskLauncher
    if (-not (Test-Path $launcherDir)) {
        New-Item -ItemType Directory -Path $launcherDir -Force | Out-Null
    }
    $uv = if ($WheelProfile) { $WheelUv } else {
        @(Get-Command uv -CommandType Application -ErrorAction Stop)[0].Source
    }
    if (-not [IO.Path]::IsPathRooted($uv) -or -not [IO.File]::Exists($uv) -or
        $uv -match '[\r\n\x00]' -or $uv -match '[\\/]WindowsApps[\\/]') {
        throw 'Logger sync publication requires the prepared uv application.'
    }
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        . (Join-Path $ScriptDir 'bootstrap-capture.ps1')
        $capability = Invoke-BootstrapOwnedCapture -FilePath (Join-Path $ScriptDir 'bootstrap-capture.exe') `
            -ArgList @('--capabilities') -TimeoutMilliseconds 30000 -CleanupMilliseconds 3000
        if ($capability.ExitCode -ne 0 -or
            ($capability.Stdout | ConvertFrom-Json -ErrorAction Stop).capabilities -cnotcontains 'finite-task-v1') {
            throw 'Logger sync requires the native finite-task provider.'
        }
    }
    foreach ($helper in @('resolve-runtime.ps1', 'bootstrap-uv.ps1', 'bootstrap-capture.ps1', 'bootstrap-capture.exe')) {
        Publish-SyncTaskFile -Source (Join-Path $ScriptDir $helper) -Destination (Join-Path $launcherDir $helper)
    }
    $repoConfig = Get-ConfigRepoRegistrationPath
    $repoConfigLine = ''
    if ($repoConfig) {
        $escapedConfigPath = $repoConfig.ConfigPath -replace "'", "''"
        $repoConfigLine = "`$env:AGENT_LOGGER_REPO_CONFIG = '$escapedConfigPath'"
        if ($repoConfig.ReposYaml) {
            $escapedReposYaml = $repoConfig.ReposYaml -replace "'", "''"
            $repoConfigLine += "`n`$env:AGENT_WORKTREES_REPOS_YAML = '$escapedReposYaml'"
        }
    }
    $source = Join-Path $ScriptDir 'logger-sync.ps1'
    if (([IO.File]::GetAttributes($source) -band
        ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) -ne 0) {
        throw 'Logger sync entry source must be an ordinary file.'
    }
    $launcherContent = [IO.File]::ReadAllText($source).Replace('__PREPARED_UV__', $uv.Replace("'", "''"))
    $launcherContent = $launcherContent.Replace('__REPO_CONFIG_LINE__', $repoConfigLine)
    Publish-SyncTaskFile -Content $launcherContent -Destination $TaskLauncher
}

function Write-LoggerDeployManifest {
    $manifestSource = ''
    $gitInfo = ${function:Get-GitInfo}
    if ($script:SourceRuntimeIdentity) {
        if (-not $script:SourceRuntimeSnapshot) { throw 'Source manifest requires a committed immutable snapshot' }
        $PluginDir = $script:SourceRuntimeSnapshot
        $ScriptDir = Join-Path $PluginDir 'scripts'
        $manifestSource = $script:SourceManifestOrigin
        $gitInfo = { param($Path) $script:SourceManifestGitInfo }
    }
    Assert-SourceRuntime
    $legacyPublication = -not $script:SourceRuntimeIdentity -and -not $env:COPILOT_EXTENSIONS_CONTEXT
    $manifest = Write-DeployManifest -Service 'agent-logger' -Plugin 'agent-logger' -InstallPath $InstallDir -PluginPath $PluginDir -VenvPath $LinkDir -GetSourceKind ${function:Get-SourceKind} -GetGitInfo $gitInfo -SourcePathOverride $manifestSource -PayloadHash (Get-PayloadHash) -VersionOverride $PackageVersion -AdditionalFields (Get-SourceRuntimeFields) -PassThru:$legacyPublication
    if ($legacyPublication) {
        $py = Get-BootstrapPython
        if (-not $py) { throw 'Command ownership publication requires a bootstrap Python interpreter' }
        $sourcePath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }
        $result = Invoke-Hidden -FilePath $py -ArgList @(
            '-I', '-B', '-X', 'utf8', (Join-Path $ScriptDir 'command_binding.py'),
            '--payload-root', $PluginDir, '--plugin-id', 'agent-logger',
            '--legacy-root', $InstallDir, '--source-payload-root', $sourcePath,
            '--project-root', $publicationProject, '--publish-legacy', '--write-manifest'
        ) -InputText ($manifest | ConvertTo-Json -Depth 6 -ErrorAction Stop)
        if ($LASTEXITCODE -ne 0) {
            throw "Command ownership validation refused Logger deploy-manifest publication: $result"
        }
        Write-Ok "Deploy manifest written (source: $($manifest.source.kind))"
    }
}

function Install-Package {
    Assert-SourceRuntime
    if (-not (Test-Path $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }
    if (-not (Test-Path $LocalBin))   { New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null }

    # Prerequisite: uv (venv + package management per the install contract).
    $uvPath = if ($WheelProfile) { $WheelUv } else { Ensure-Uv -InstallRoot $InstallDir }
    if (-not $uvPath) {
        Write-Fail 'uv is required but could not be resolved or acquired'
        exit 1
    }
    [void](Invoke-VersionedSlotClean)
    if ($script:RuntimeConstructionReuse) {
        $selected = Join-Path $InstallDir 'current-version'
        if (-not (Test-Path -LiteralPath $selected) -or
            ([IO.File]::ReadAllText($selected)).Trim() -ne $SrcVersion) {
            if (-not (Invoke-VersionedActivate)) { throw 'Retained runtime activation failed' }
        } else {
            if (-not (Test-LoggerRuntimeHealthy)) { throw 'Retained runtime slot failed its health gate; not activating' }
            Assert-SourceRuntime
            Deploy-ResolverHelpers
            Assert-SourceRuntime
        }
        Publish-PayloadSnapshot | Out-Null
        Write-SyncTaskLauncher
        if ($publishGlobalBinstubs) {
            Write-Binstubs -PythonExe $LinkPython
            Deploy-SelfProvisioningBinstub
        }
        Write-LoggerDeployManifest
        return
    }

    if (-not $WheelProfile) { Ensure-UvIndex -UvCommand $uvPath }

    # SAC-safe venv: prefer a signed base Python via --copies; rebuild unsigned.
    Invoke-VersionedSlotClean
    if (-not (New-LoggerApplicationVenv)) {
        Write-Fail "Failed to create venv at $VenvDir"
        exit 1
    }

    # Pre-strip any locked console-script trampoline so uv can overwrite it
    # (Windows denies overwriting an in-use .exe -- os error 5).
    Remove-ConsoleTrampolines -VenvDir $VenvDir
    Remove-LoggerTrampolines -VenvDir $VenvDir

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $bootstrapResult = Invoke-UvPipInstallResilient -UvCommand $uvPath -Arguments @('--python', $VenvPython, 'setuptools>=83.0.0', 'pyyaml>=6.0', '--quiet')
    if ($bootstrapResult.ExitCode -ne 0) {
        $ErrorActionPreference = $prevEAP
        Write-Fail "Build prerequisites install failed"
        if ($bootstrapResult.Output) { Write-Host ($bootstrapResult.Output | Out-String) }
        exit 1
    }
    # Local first-party code still resolves its external and build dependencies
    # through the configured, seasoned index, in one retained transaction.
    $installArgs = @('--python', $VenvPython)
    foreach ($lib in @(
        @{
            Name = 'configuration-layers'
            Package = 'agent-configuration-layers'
            Dir = 'configuration-layers'
        },
        @{
            Name = 'config-migrate'
            Package = 'agent-config-migrate'
            Dir = 'config-migrate'
        },
        @{
            Name = 'agent-procutil'
            Package = 'agent-procutil'
            Dir = 'agent-procutil'
        },
        @{
            Name = 'single-instance-lease'
            Package = 'agent-single-instance-lease'
            Dir = 'single-instance-lease'
        },
        @{
            Name = 'update-driver'
            Package = 'agent-update-driver'
            Dir = 'update-driver'
        },
        @{
            Name = 'dropin-registry'
            Package = 'agent-dropin-registry'
            Dir = 'dropin-registry'
        },
        @{
            Name = 'plugin-resolve'
            Package = 'agent-plugin-resolve'
            Dir = 'plugin-resolve'
        },
        @{
            Name = 'plugin-activation'
            Package = 'agent-plugin-activation'
            Dir = 'plugin-activation'
        }
    )) {
        # Prefer the plugin-local vendored copy; fall back to the monorepo's
        # top-level libs\ directory for a local dev checkout where the payload
        # was staged without its own libs\ copy (mirrors install.sh's own
        # ${PLUGIN_DIR}/../../libs/<lib> fallback).
        $libPath = Join-Path $PluginDir "libs\$($lib.Dir)"
        if (-not (Test-Path (Join-Path $libPath 'pyproject.toml'))) {
            $monorepoLibPath = Join-Path $PluginDir "..\..\libs\$($lib.Dir)"
            if (Test-Path (Join-Path $monorepoLibPath 'pyproject.toml')) {
                $libPath = $monorepoLibPath
            }
        }
        if (-not (Test-Path (Join-Path $libPath 'pyproject.toml'))) { continue }
        $installArgs += @('--reinstall-package', $lib.Package, $libPath)
    }
    $installArgs += @('--reinstall-package', 'agent-logger', $PluginDir, '--quiet')
    $installResult = Invoke-UvPipInstallResilient -UvCommand $uvPath -PayloadDirToScrub $PluginDir -Arguments $installArgs
    $out = $installResult.Output
    $result = $installResult.ExitCode
    $ErrorActionPreference = $prevEAP
    if ($result -ne 0) {
        Write-Fail "Package install failed (exit $result)"
        if ($out) { Write-Host ($out | Out-String) }
        exit 1
    }
    Write-Ok "installed agent-logger package"

    # Strip the uv-regenerated console-script trampolines (SAC-blocked, unused).
    Remove-ConsoleTrampolines -VenvDir $VenvDir
    Remove-LoggerTrampolines -VenvDir $VenvDir
    # Versioned layout (#581): health-gate the slot + swap the `.venv` junction.
    # Everything below (binstubs, task, manifest) resolves through the link.
    if (-not (Invoke-VersionedActivate)) { exit 1 }

    Assert-SourceRuntime
    Publish-PayloadSnapshot | Out-Null
    Write-SyncTaskLauncher
    if ($publishGlobalBinstubs) {
        # Binstubs: .ps1 primary + .cmd fallback that invoke `python -m`
        # (never the SAC-blocked console-script trampolines). Point at the stable
        # `.venv` link ($LinkPython), never a versions/<v> absolute a `gc` could remove.
        Write-Binstubs -PythonExe $LinkPython
        # The primary `agent-logger` entrypoint is a SELF-PROVISIONING binstub
        # (deployed byte-identically at stamp + here) so it rebuilds the runtime on
        # first use on a stamped-only box; post-provision it fast-paths the slot.
        Deploy-SelfProvisioningBinstub
        Write-Ok "published compatibility binstubs into $LocalBin"
    } else {
        Write-Ok "scoped install keeps runtime helpers inside $InstallDir"
    }

    # Machine-local config schema migration (idempotent + atomic). Non-fatal.
    try {
        $env:PYTHONUTF8 = '1'
        & $VenvPython -I -m agent_logger config-migrate 2>&1 | ForEach-Object { Write-Host "  $_" }
    } catch {
        Write-Warn "config migration skipped: $_"
    }

    # Record the deploy footprint (source: local vs marketplace).
    Write-LoggerDeployManifest
}

function New-SyncTaskAction {
    Write-SyncTaskLauncher
    if (-not (Test-Path -LiteralPath $TaskLauncher)) {
        return $null
    }
    # STABLE host binary, never the invoking process's own path: (Get-Process
    # -Id $PID).Path resolves to whatever happened to launch *this* install.ps1
    # invocation (a Copilot CLI wrapper, a different pwsh/powershell install, a
    # differently-versioned host after a PATH update, ...) -- that is exactly
    # the kind of run-to-run drift that defeats an idempotent, compare-before-
    # write task registration: the resolved action would legitimately differ
    # on almost every run even though nothing about the sync task itself
    # changed, forcing a real (and often access-denied) rewrite every time.
    # Prefer `pwsh` (matches this facility's other scheduled-task launchers --
    # agent-index/agent-dispatch/agent-codespaces all resolve a fixed system
    # shell the same way), falling back to the well-known Windows PowerShell
    # path so this never depends on PATH contents at all.
    $pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
    $taskHost = if ($pwshCmd) { $pwshCmd.Source } else { Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe' }
    $native = Join-Path (Split-Path -Parent $TaskLauncher) 'bootstrap-capture.exe'
    $log = Join-Path (Join-Path $InstallDir 'logs') 'session-sync.log'
    return New-ScheduledTaskAction -Execute $native `
        -Argument ('--task 1515000 15000 "' + $log + '" "' + $InstallDir + '" "' +
            $taskHost + '" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $TaskLauncher + '"')
}

function Test-SyncTaskActionCurrent {
    # True when the task already exists and its registered action already
    # matches the freshly-resolved desired action -- so the caller can skip
    # Set-ScheduledTask entirely. The task's action is meant to be byte-
    # identical across routine updates (a stable launcher + a stable host
    # binary resolve the live runtime internally); writing it again when
    # nothing changed only risks an unnecessary Access-Denied WARN on a
    # non-elevated run for zero effect.
    param($Action)
    $existing = Get-LoggerScheduledTask
    if (-not $existing) { return $false }
    $existingAction = @($existing.Actions) | Select-Object -First 1
    return $existingAction -and
        $existingAction.Execute -eq $Action.Execute -and
        ("$($existingAction.Arguments)").Trim() -eq ("$($Action.Arguments)").Trim()
}

function Register-SyncTask {
    $action = New-SyncTaskAction
    if (-not $action) {
        throw "Cannot register scheduled task: no provisioned agent-logger runtime"
    }
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(5) `
        -RepetitionInterval (New-TimeSpan -Hours 4)
    $trigger.Repetition.StopAtDurationEnd = $false
    # 30-min cap: the first sync cold-copies the whole session history (can take
    # 10+ min over a network/CIFS path); a 10-min limit killed it mid-copy.
    # Incremental runs finish in seconds.
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
    # Optional per-machine S4U logon policy (~/.copilot-extensions/windows-task-policy.json).
    # Defaults to Interactive (no elevation); honors s4u when explicitly opted in.
    $loggerPolicyPath = if ($env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY) {
        $env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY.Trim()
    } elseif ($env:USERPROFILE) {
        Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'windows-task-policy.json'
    } else { '' }
    $loggerLogonType = 'Interactive'
    if ($loggerPolicyPath -and (Test-Path -LiteralPath $loggerPolicyPath)) {
        $lpItem = Get-Item -LiteralPath $loggerPolicyPath -Force -ErrorAction Stop
        if ($lpItem.PSIsContainer -or ($lpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $lpItem.Length -gt 16384) {
            throw 'Windows task policy must be a bounded ordinary file'
        }
        $lpDoc = [IO.File]::ReadAllText($lpItem.FullName) | ConvertFrom-Json -ErrorAction Stop
        if ($lpDoc.schema -cne 'copilot-extensions.windows-task-policy' -or
            $lpDoc.version -ne 1 -or
            ($lpDoc.version -isnot [int] -and $lpDoc.version -isnot [long])) {
            throw 'Unsupported windows-task-policy document'
        }
        $lpVal = ([string]$lpDoc.logon_type).Trim().ToLowerInvariant()
        if ($lpVal -ceq 's4u') { $loggerLogonType = 'S4U' }
        elseif ($lpVal -ceq 'interactive') { $loggerLogonType = 'Interactive' }
        else { throw "Unsupported windows-task-policy logon_type: $($lpDoc.logon_type)" }
    }
    if ($loggerLogonType -ceq 'S4U') {
        $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
    } else {
        $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
    }

    $existingLoggerTask = Get-LoggerScheduledTask
    if ($existingLoggerTask) {
        $existingLogon = if ($existingLoggerTask.Principal) { "$($existingLoggerTask.Principal.LogonType)" } else { '' }
        $logonMatches = (-not $existingLogon) -or ($existingLogon -eq $loggerLogonType)
        if ((Test-SyncTaskActionCurrent -Action $action) -and $logonMatches) {
            Write-Ok "scheduled task already correct (every 4h) -- left registered as-is"
            return
        }
        try {
            if (-not $logonMatches) {
                Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                    -Settings $settings -Principal $principal `
                    -Description 'Agent Logger -- push Copilot session data to the configured target every 4 hours.' `
                    -Force -ErrorAction Stop | Out-Null
            } else {
                Set-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                    -Settings $settings -Principal $principal -ErrorAction Stop | Out-Null
            }
            Write-Changed "scheduled task updated (every 4h)"
        } catch {
            Write-TaskAccessDeniedWarning $_ 'update'
        }
    } else {
        try {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                -Settings $settings -Principal $principal `
                -Description 'Agent Logger -- push Copilot session data to the configured target every 4 hours.' `
                -ErrorAction Stop | Out-Null
            Write-Changed "scheduled task registered (every 4h)"
        } catch {
            Write-TaskAccessDeniedWarning $_ 'register'
        }
    }
}

function Test-IsAccessDenied {
    param($ErrorRecord)
    # Mirror agent-index's Test-AccessDenied classifier (scripts/install.ps1):
    # check the exception TYPE first (locale-independent), and only fall back
    # to the message text -- Task Scheduler's Access Denied surfaces as a .NET
    # UnauthorizedAccessException, but a non-English Windows can localize the
    # message string.
    return ("$($ErrorRecord.Exception.Message)" -match '(?i)access is denied' `
            -or $ErrorRecord.Exception -is [UnauthorizedAccessException])
}

function Write-TaskAccessDeniedWarning {
    param($ErrorRecord, [string]$Verb)
    if (-not (Test-IsAccessDenied $ErrorRecord)) {
        throw $ErrorRecord
    }
    # A task (or, for a brand-new task, the Tasks folder entry Task Scheduler
    # creates for it) whose DACL only grants the current user Read/Synchronize
    # (owner BUILTIN\Administrators) was registered/touched by a prior elevated
    # run. Task Scheduler enforces that ACL regardless of who the task *runs
    # as* -- a non-elevated Set-ScheduledTask/Register-ScheduledTask/
    # Unregister-ScheduledTask on it fails with Access Denied even though the
    # task's own principal is the current user. Recovering the ACL itself
    # requires one elevated action; don't fail the whole install over it.
    Write-Warn2 "could not $Verb scheduled task '$TaskName' (Access is denied); left unchanged"
    Write-Warn2 "one-time fix (run once from an elevated prompt, then re-run this installer):"
    Write-Warn2 "  schtasks /Delete /TN `"$TaskName`" /F"
}

function Update-SyncTaskBinding {
    $existingTask = Get-LoggerScheduledTask
    if ($existingTask) {
        $action = New-SyncTaskAction
        if (-not $action) {
            Write-Warn2 "scheduled task left unchanged: no provisioned runtime"
            return
        }
        $desiredLogon = 'Interactive'
        $loggerPolicyPath = if ($env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY) {
            $env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY.Trim()
        } elseif ($env:USERPROFILE) {
            Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'windows-task-policy.json'
        } else { '' }
        if ($loggerPolicyPath -and (Test-Path -LiteralPath $loggerPolicyPath)) {
            $lpItem = Get-Item -LiteralPath $loggerPolicyPath -Force -ErrorAction Stop
            if ($lpItem.PSIsContainer -or ($lpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $lpItem.Length -gt 16384) {
                throw 'Windows task policy must be a bounded ordinary file'
            }
            $lpDoc = [IO.File]::ReadAllText($lpItem.FullName) | ConvertFrom-Json -ErrorAction Stop
            if ($lpDoc.schema -cne 'copilot-extensions.windows-task-policy' -or
                $lpDoc.version -ne 1 -or
                ($lpDoc.version -isnot [int] -and $lpDoc.version -isnot [long])) {
                throw 'Unsupported windows-task-policy document'
            }
            $lpVal = ([string]$lpDoc.logon_type).Trim().ToLowerInvariant()
            if ($lpVal -ceq 's4u') { $desiredLogon = 'S4U' }
            elseif ($lpVal -ceq 'interactive') { $desiredLogon = 'Interactive' }
            else { throw "Unsupported windows-task-policy logon_type: $($lpDoc.logon_type)" }
        }
        $existingLogon = if ($existingTask.Principal) { "$($existingTask.Principal.LogonType)" } else { '' }
        $logonMatches = (-not $existingLogon) -or ($existingLogon -eq $desiredLogon)
        if ((Test-SyncTaskActionCurrent -Action $action) -and $logonMatches) {
            Write-Ok "scheduled task already current -- not re-registering"
            return
        }
        try {
            if (-not $logonMatches) {
                $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType $desiredLogon -RunLevel Limited
                Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $existingTask.Triggers `
                    -Settings $existingTask.Settings -Principal $principal `
                    -Description 'Agent Logger -- push Copilot session data to the configured target every 4 hours.' `
                    -Force -ErrorAction Stop | Out-Null
            } else {
                Set-ScheduledTask -TaskName $TaskName -Action $action -ErrorAction Stop | Out-Null
            }
            Write-Changed "scheduled task runtime updated"
        } catch {
            Write-TaskAccessDeniedWarning $_ 'update'
        }
    } else {
        Write-Ok "package updated (task not registered)"
    }
}

function Deploy-SelfProvisioningBinstub {
    # The primary `agent-logger` binstub (.ps1 primary + .cmd fallback), SELF-
    # PROVISIONING (#1393): fast-path the built versioned slot's python; if no
    # slot is built yet (a `stamp` deferred the venv), provision on first use by
    # delegating to the selected snapshot's queued dispatcher. Opt out with
    # AGENT_LOGGER_NO_SELFPROVISION=1. Deployed byte-
    # identically at stamp AND during Install-Package so a provision triggered by
    # this very binstub never rewrites the .cmd it is mid-execution.
    if (-not (Test-Path $LocalBin)) { New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    if ($env:OS -ne 'Windows_NT') {
        $stubPath = Join-Path $LocalBin 'agent-logger'
        $stubContent = @'
#!/usr/bin/env bash
export PYTHONUTF8=1
_root="$HOME/.agent-logger"
AGENT_RT_PY=""
_resolver="$_root/bin/resolve-runtime.sh"
if [ ! -f "$_resolver" ] ||
   ! grep -Fq '# Trace contract: normal/read-only/ready-v1' "$_resolver"; then
    echo '[agent-logger] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.' >&2
    exit 126
fi
AGENT_RT_ROOT="$_root"
AGENT_RT_RESOLVE_TRACE_MODE=ready
. "$_resolver"
if [ -n "$AGENT_RT_PY" ]; then
    export AGENT_RT_ROOT="${AGENT_RT_ROOT:-$_root}"
    export AGENT_LOGGER_HOME="$AGENT_RT_ROOT"
    exec "$AGENT_RT_PY" -m agent_logger "$@"
fi
_payload="$(cat "$_root/payload-dir" 2>/dev/null)"
_shim="$_payload/bin/agent-logger"
_gate="$_payload/scripts/runtime-gate.sh"
if [ -z "$_payload" ] || [ ! -x "$_shim" ]; then
    echo '[agent-logger] selected snapshot command not found; re-enable/update the plugin.' >&2
    exit 127
fi
if [ ! -f "$_gate" ] ||
   ! grep -Fq '# Installation driver contract: logger-first-use-v1' "$_gate"; then
    echo '[agent-logger] selected snapshot lacks the queued command contract; re-enable/update the plugin.' >&2
    exit 126
fi
export COPILOT_PLUGIN_ROOT="$_payload"
exec "$_shim" "$@"
'@
        [System.IO.File]::WriteAllText($stubPath, $stubContent, $utf8NoBom)
        Write-Ok "Binstub: $stubPath"
        return
    }
    $ps1Path = Join-Path $LocalBin 'agent-logger.ps1'
    $ps1Content = @'
$env:PYTHONUTF8 = '1'
$_root = Join-Path $env:USERPROFILE '.agent-logger'
$_resolver = Join-Path $_root 'bin\resolve-runtime.ps1'
if (-not (Test-Path -LiteralPath $_resolver) -or
    -not (Select-String -LiteralPath $_resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
    [Console]::Error.WriteLine('[agent-logger] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
function _Resolve-Py([string]$TraceMode = 'ready') {
    $AgentRtPy = $null
    $env:AGENT_RT_ROOT = $_root
    . $_resolver -TraceMode $TraceMode
    if ($AgentRtPy -and $env:AGENT_RT_ROOT) {
        $env:AGENT_LOGGER_HOME = $env:AGENT_RT_ROOT
    }
    return $AgentRtPy
}
$_py = _Resolve-Py
if ($_py) { & $_py -m agent_logger @args; exit $LASTEXITCODE }
if ($env:AGENT_LOGGER_NO_SELFPROVISION) { [Console]::Error.WriteLine('[agent-logger] runtime not provisioned (AGENT_LOGGER_NO_SELFPROVISION set).'); exit 1 }
$_snap = ''
try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_shim = if ($_snap) { Join-Path $_snap 'bin\agent-logger.ps1' } else { '' }
if (-not ($_shim -and (Test-Path -LiteralPath $_shim -PathType Leaf))) {
    [Console]::Error.WriteLine('[agent-logger] cannot self-provision: selected snapshot command not found. Re-enable/update the plugin, then retry.')
    exit 127
}
$_gate = Join-Path $_snap 'scripts\runtime-gate.ps1'
if (-not (Test-Path -LiteralPath $_gate -PathType Leaf) -or -not (
    Select-String -LiteralPath $_gate -SimpleMatch '# Installation driver contract: logger-first-use-v1' -Quiet
)) {
    [Console]::Error.WriteLine('[agent-logger] selected snapshot lacks the queued command contract. Re-enable/update the plugin, then retry.')
    exit 126
}
$env:COPILOT_PLUGIN_ROOT = $_snap
& $_shim @args
exit $LASTEXITCODE
'@
    [System.IO.File]::WriteAllText($ps1Path, $ps1Content, $utf8NoBom)

    $cmdPath = Join-Path $LocalBin 'agent-logger.cmd'
    # cmd fallback: delegate to the .ps1 binstub so resolution stays uniform with
    # the canonical resolve-runtime.ps1 chain and self-provisioning is shared.
    $cmdContent = @'
@echo off
setlocal
set "PYTHONUTF8=1"
set "_PS1=%USERPROFILE%\.local\bin\agent-logger.ps1"
if not exist "%_PS1%" (echo [agent-logger] binstub not found: %_PS1%>&2 & exit /b 127)
where pwsh >nul 2>&1
if %ERRORLEVEL%==0 (pwsh -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*) else (powershell -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*)
exit /b %ERRORLEVEL%
'@
    [System.IO.File]::WriteAllText($cmdPath, $cmdContent, $utf8NoBom)
    Write-Ok "Binstub: $cmdPath (+ .ps1, self-provisioning)"
}

function Deploy-AuxiliaryCompatibilityBinstubs {
    <# Publish legacy/global fallbacks for every auxiliary payload command.

       The wrapper does not select the runtime itself. It resolves the durable
       payload marker written by stamp, then delegates to that payload's
       generated command shim so command ownership and first-use provisioning
       remain attributable to the plugin that supplied the capability. #>
    if (-not (Test-Path $LocalBin)) {
        New-Item -ItemType Directory -Path $LocalBin -Force | Out-Null
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($name in $BinstubNames | Where-Object { $_ -ne 'agent-logger' }) {
        $ps1Path = Join-Path $LocalBin "$name.ps1"
        $ps1Content = @'
$ErrorActionPreference = 'Stop'
$_command = '__COMMAND__'
$_root = Join-Path $env:USERPROFILE '.agent-logger'
$_payload = ''
try { $_payload = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_shim = if ($_payload) { Join-Path $_payload "bin\$($_command).ps1" } else { '' }
if (-not ($_shim -and (Test-Path -LiteralPath $_shim))) {
    [Console]::Error.WriteLine("[$_command] owning payload shim not found: $_shim")
    [Console]::Error.WriteLine("[$_command] re-enable/update agent-logger, then retry.")
    exit 127
}
$_gate = Join-Path $_payload 'scripts\runtime-gate.ps1'
if (-not (Test-Path -LiteralPath $_gate -PathType Leaf) -or -not (
    Select-String -LiteralPath $_gate -SimpleMatch '# Installation driver contract: logger-first-use-v1' -Quiet
)) {
    if (-not (Test-Path -LiteralPath $_gate -PathType Leaf) -or -not (
        Select-String -LiteralPath $_gate -SimpleMatch 'AGENT_LOGGER_NO_SELFPROVISION' -Quiet
    )) {
        [Console]::Error.WriteLine("[$_command] selected snapshot lacks non-provisioning dispatch support; re-enable/update agent-logger.")
        exit 126
    }
    $_resolver = Join-Path $_payload 'scripts\resolve-runtime.ps1'
    if (-not (Test-Path -LiteralPath $_resolver -PathType Leaf) -or -not (
        Select-String -LiteralPath $_resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet
    )) {
        [Console]::Error.WriteLine("[$_command] read-only runtime resolver is unavailable; re-enable/update agent-logger.")
        exit 126
    }
    # The old gate owns effective-context resolution, but never construction.
    $env:AGENT_LOGGER_NO_SELFPROVISION = '1'
}
$env:COPILOT_PLUGIN_ROOT = $_payload
& $_shim @args
exit $LASTEXITCODE
'@.Replace('__COMMAND__', $name)
        [System.IO.File]::WriteAllText($ps1Path, $ps1Content, $utf8NoBom)

        $cmdPath = Join-Path $LocalBin "$name.cmd"
        $cmdContent = @'
@echo off
setlocal
set "PYTHONUTF8=1"
set "_PS1=%USERPROFILE%\.local\bin\__COMMAND__.ps1"
if not exist "%_PS1%" (echo [__COMMAND__] binstub not found: %_PS1%>&2 & exit /b 127)
where pwsh >nul 2>&1
if %ERRORLEVEL%==0 (pwsh -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*) else (powershell -NoProfile -ExecutionPolicy Bypass -File "%_PS1%" %*)
exit /b %ERRORLEVEL%
'@.Replace('__COMMAND__', $name)
        [System.IO.File]::WriteAllText($cmdPath, $cmdContent, $utf8NoBom)
    }
    $auxiliaryCount = @(
        $BinstubNames | Where-Object { $_ -ne 'agent-logger' }
    ).Count
    Write-Ok "Auxiliary compatibility binstubs: $auxiliaryCount commands on PATH"
}

function Invoke-Stamp {
    # Fast base install (#1393, snapshot slot model): copy the payload SOURCE into
    # ~/.agent-logger/snapshots/<ver>/, record markers, and deploy ONLY the
    # self-provisioning `agent-logger` binstub -- deferring the venv build (and the
    # 5 auxiliary binstubs + scheduled task) to a provision on first use. No venv,
    # no uv; never holds the marketplace payload open (copies from the already
    # self-staged $PluginDir).
    Write-Step 'agent-logger stamp; runtime deferred to first use'
    if (-not $SrcVersion) { Write-Fail 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    foreach ($dir in @($InstallDir, $LocalBin)) {
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    }
    Assert-SourceRuntime
    Deploy-ResolverHelpers
    Publish-PayloadSnapshot | Out-Null
    if ($publishGlobalBinstubs) {
        Deploy-SelfProvisioningBinstub
        Deploy-AuxiliaryCompatibilityBinstubs
        Write-Ok 'Stamped: agent-logger command family on PATH; runtime provisions on first use.'
    } else {
        Write-Ok 'Stamped: installation-scoped payload snapshot published without global PATH wrappers.'
    }
}

function Get-FiniteUninstallPython {
    param([Parameter(Mandatory)][string]$InstallRoot)
    Initialize-LoggerBootstrap -Operation Inspect -TimeoutMilliseconds 30000
    $candidate = $script:LoggerInstallerSelection.Python
    $probe = @'
import sys
assert sys.version_info >= (3, 10)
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
    $nativeError = ''
    $selected = Invoke-Hidden -FilePath $candidate -ArgList @(
        '-I', '-B', '-c', $probe, $InstallRoot, $candidate
    ) -ErrorOutput ([ref]$nativeError)
    if ($LASTEXITCODE -eq 0 -and $selected -and [IO.File]::Exists($selected.Trim())) {
        return $selected.Trim()
    }
    return $null
}

function Get-LoggerUninstallTaskNames {
    $names = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    [void]$names.Add($TaskName)
    foreach ($candidate in @(Get-ScheduledTask -ErrorAction Stop)) {
        if (-not $candidate.PSObject.Properties['TaskName'] -or
            -not $candidate.PSObject.Properties['TaskPath'] -or
            -not $candidate.PSObject.Properties['Actions']) { continue }
        if ($candidate.TaskPath -ne '\' -or
            $candidate.TaskName -notmatch '^Agent Logger Session Sync(?: - [a-f0-9]{12})?$') { continue }
        $bound = $false
        foreach ($action in @($candidate.Actions)) {
            if ($action.PSObject.Properties['Arguments'] -and
                "$($action.Arguments)".IndexOf(('"' + $TaskLauncher + '"'),
                    [StringComparison]::OrdinalIgnoreCase) -ge 0) { $bound = $true }
        }
        if (-not $bound) { continue }
        if (-not $candidate.PSObject.Properties['Principal'] -or
            -not $candidate.Principal.UserId) { throw 'Logger task ownership cannot be revalidated' }
        $owner = $candidate.Principal.UserId
        if ($owner -notlike 'S-1-*') {
            $owner = ([Security.Principal.NTAccount]::new($owner)).Translate(
                [Security.Principal.SecurityIdentifier]).Value
        }
        if ($owner -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {
            throw 'Logger task runtime is owned by another account; uninstall refused'
        }
        [void]$names.Add($candidate.TaskName)
    }
    return @($names | Sort-Object)
}

try {
    . (Join-Path $ScriptDir 'versioned_runtime_native.ps1')
    . (Join-Path $ScriptDir 'source-runtime.ps1')
    $PackageVersion = $SrcVersion
    $SourceRuntimeIdentity = $null
    if ($Action -in @('install', 'update', 'provision', 'stamp')) { Initialize-SourceRuntime }
    if ($WheelProfile) {
        Initialize-NativeWheelRuntime -Python $WheelPython -Profile $WheelProfile `
            -Directory $WheelDirectory -Payload $PluginDir -Plugin 'agent-logger' -Root $InstallDir
        $script:VenvPythonw = Join-Path $VenvDir 'Scripts\pythonw.exe'
        $script:LinkPythonw = $script:VenvPythonw
    }
    if ($Action -ne 'status') { Enter-LoggerInstallLock }
    if ($Action -in @('install', 'update', 'provision', 'stamp')) { Assert-SourceRuntime }
    if ($Action -in @('install', 'update', 'provision')) {
        . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
        Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
    }
switch ($Action) {
    'stamp' {
        if (-not $script:SkipStamp) { Invoke-Stamp }
    }
    'provision' {
        if (-not $script:SkipPackageInstall) { Install-Package }
        Write-Ok "runtime provisioned"
    }
    'install' {
        if (-not $script:SkipPackageInstall) { Install-Package }
        Sync-LoggerScheduledTask
        Write-Ok "install complete"
    }
    'update' {
        if (-not $script:SkipPackageInstall) { Install-Package }
        Sync-LoggerScheduledTask -LifecycleAction update
    }
    'uninstall' {
        $uninstallPython = Get-FiniteUninstallPython -InstallRoot $InstallDir
        if (-not $uninstallPython) { throw 'Logger uninstall requires an existing external Python 3.10+ outside runtime and prefix closure' }
        $uninstallGuardArgs = @('-I', '-B', (Join-Path $PSScriptRoot 'uninstall_guard.py'), '--root', $InstallDir)
        $guardError = ''
        $null = Invoke-Hidden -FilePath $uninstallPython -ArgList $uninstallGuardArgs -ErrorOutput ([ref]$guardError)
        if ($LASTEXITCODE -ne 0) { throw $guardError }
        if ($DryRun) { Write-Host '(dry run -- nothing will be changed)' -ForegroundColor Yellow }
        foreach ($uninstallTaskName in @(Get-LoggerUninstallTaskNames)) {
            if (Get-ScheduledTask -TaskName $uninstallTaskName -ErrorAction SilentlyContinue) {
                if ($DryRun) {
                    Write-Host "[dry-run] would remove scheduled task: $uninstallTaskName"
                } else {
                    Disable-ScheduledTask -TaskName $uninstallTaskName -ErrorAction Stop | Out-Null
                    $task = Get-ScheduledTask -TaskName $uninstallTaskName -ErrorAction Stop
                    if ($task.State -in @('Running', 'Queued', 'Unknown')) {
                        throw 'Active Logger sync task; uninstall refused after disabling new scheduled starts'
                    }
                    Unregister-ScheduledTask -TaskName $uninstallTaskName -Confirm:$false
                    Write-Changed "scheduled task removed (config at $InstallDir kept)"
                }
            } else {
                Write-Warn2 "no scheduled task found"
            }
        }
        if (-not $DryRun) {
            $guardError = ''
            $null = Invoke-Hidden -FilePath $uninstallPython -ArgList ($uninstallGuardArgs + @('--idle', '--prepare')) -ErrorOutput ([ref]$guardError)
            if ($LASTEXITCODE -ne 0) { throw $guardError }
        }
        if ($publishGlobalBinstubs) {
            $guardError = ''
            $commandAction = if ($DryRun) { '--command-names' } else { '--remove-commands' }
            $ownedCommandOutput = Invoke-Hidden -FilePath $uninstallPython -ArgList ($uninstallGuardArgs + @($commandAction)) -ErrorOutput ([ref]$guardError)
            if ($LASTEXITCODE -ne 0) { throw $guardError }
            $ownedCommands = @($ownedCommandOutput -split '\r?\n' | Where-Object { $_ -match '\.(ps1|cmd)$' })
            if ($DryRun) {
                foreach ($name in $ownedCommands) {
                    Write-Host "[dry-run] would remove binstub: $(Join-Path $LocalBin $name)"
                }
            }
            if (-not $DryRun) { Write-Changed "binstubs removed from $LocalBin" }
        } else {
            Write-Changed 'scoped install left legacy global binstubs unchanged'
        }
        if ($DryRun) {
            Write-Host '[dry-run] would remove runtime generations, snapshots, generated dispatchers and runtime selectors'
            Write-Host "[dry-run] config/session-state at $InstallDir would be kept (agent-logger uninstall never removes it)"
            Write-Host 'agent-logger uninstall dry run complete -- nothing was changed' -ForegroundColor Yellow
        } else {
            $guardError = ''
            $null = Invoke-Hidden -FilePath $uninstallPython -ArgList (
                $uninstallGuardArgs + @('--idle', '--prepare', '--remove-runtime', '--shell', (Get-Process -Id $PID).Path)
            ) -ErrorOutput ([ref]$guardError)
            if ($LASTEXITCODE -ne 0) { throw $guardError }
            Write-Changed 'runtime generations and generated dispatchers removed (config/session-state kept)'
        }
    }
    'status' {
        if (Test-Path $LinkPython) {
            Write-Ok ("installed: " + (& $LinkPython -m agent_logger version))
            & $LinkPython -m agent_logger.sync.engine status
        } else {
            Write-Warn2 "not installed (run: install.ps1 install)"
        }
        if (-not $publishGlobalBinstubs) {
            Write-Ok 'global compatibility binstubs suppressed for installation-scoped runtime'
        } elseif (Test-Path $BinstubPs1) {
            Write-Ok "binstub present (session-sync.ps1)"
        } elseif (Test-Path $BinstubCmd) {
            Write-Warn2 "only the .cmd binstub is present (missing session-sync.ps1)"
        } else {
            Write-Warn2 "binstub not deployed"
        }
        if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {
            Write-Ok 'Windows scheduling unavailable; on-demand sync remains available'
        } elseif (Get-LoggerScheduledTask) {
            Write-Ok "scheduled task present"
        } else {
            Write-Warn2 "scheduled task not registered"
        }
    }
}

} finally {
    try {
        if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') {
            Stop-RuntimeConstruction
        }
    } finally {
        if ($script:InstallLockStream) { $script:InstallLockStream.Dispose() }
    }
}
