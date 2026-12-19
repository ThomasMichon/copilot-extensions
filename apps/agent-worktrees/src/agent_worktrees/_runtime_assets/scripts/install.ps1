<#
.SYNOPSIS
    Worktree Session Manager - standardized installer interface.

.DESCRIPTION
    Manages the worktree session infrastructure lifecycle: install, uninstall,
    start, stop, status, update-config, update.

    Shared runtime (venv, package, wrappers) lives at ~/.agent-worktrees/.
    Per-project config and state lives at ~/.{project}/.
    Binstubs go to ~/.local/bin/.

    Run from the repo root:
      pwsh -File plugins\agent-worktrees\scripts\install.ps1 install
      pwsh -File plugins\agent-worktrees\scripts\install.ps1 install -ProjectName my-repo
      pwsh -File plugins\agent-worktrees\scripts\install.ps1 status

.PARAMETER Action
    Lifecycle action to perform.

.PARAMETER ProjectName
    Project name (e.g. 'my-project'). Defaults to an existing config matching
    the basename of the current directory.

.PARAMETER RuntimeOnly
    On install/update: skip project inference and adoption. Cannot be combined
    with ProjectName. Shared runtime preparation and integration are unchanged.

.PARAMETER InstallDir
    Exact runtime installation root. Structured context callers must supply the
    root selected by the installation-context resolver.

.PARAMETER BootstrapPython
    Existing absolute Python executable supplied by the cold hook. Ownership
    admission still runs through the canonical lifecycle helper.

.PARAMETER Owner
    Claiming worktree root for dev and dev-release. Dev requires its source
    payload to belong to that worktree. Omission resolves the source Git root.

.PARAMETER RemoveConfig
    On uninstall: also delete project config and worktree session metadata.

.PARAMETER Force
    Overwrite config without drift confirmation.

.PARAMETER ZeroDowntime
    Deprecated no-op. Update now auto-detects and cuts over a live
    status-monitor whenever possible.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'uninstall', 'start', 'stop', 'status', 'update-config', 'update', 'refresh-profiles', 'stamp', 'provision', 'repair', 'dev', 'dev-release', 'publish-runtime-helpers')]
    [string]$Action = 'status',

    [string]$ProjectName,
    [switch]$RuntimeOnly,

    [string]$InstallDir,
    [string]$InstallSource,
    [ValidateScript({ -not [double]::IsNaN($_) -and -not [double]::IsInfinity($_) -and $_ -gt 0 })]
    [double]$InputTimeout = 600,
    [Parameter(DontShow)][string]$RuntimeSourceDescriptor,
    [string]$BootstrapPython,
    [Parameter(DontShow)][switch]$ProvisionMissingRuntime,
    [Parameter(DontShow)][string]$RuntimePublicationPlan,
    [Parameter(DontShow)][string]$RuntimePublicationDigest,
    [string]$Owner,
    [switch]$RemoveConfig,
    [switch]$Force,
    [switch]$ZeroDowntime,
    [string]$WheelProfile,
    [string]$WheelDirectory,
    [string]$WheelPython,
    [string]$WheelUv
)

$script:InstallerDiagnosticFallbackOutputs = @()
$script:InstallerDiagnosticFallbackNativeFailed = $false
$script:InstallerDiagnosticFallbackNativeSource = [IO.Path]::Combine($PSScriptRoot, 'installer-diagnostics-native.cs')
function Initialize-InstallerDiagnosticFallbackOutputs {
    if ($script:InstallerDiagnosticFallbackNativeFailed) { return $false }
    try {
        if (-not ('InstallerDiagnosticsPipeV1' -as [type])) {
            Add-Type -TypeDefinition ([IO.File]::ReadAllText($script:InstallerDiagnosticFallbackNativeSource))
        }
        if ($script:InstallerDiagnosticFallbackOutputs.Count -eq 0) {
            $script:InstallerDiagnosticFallbackOutputs = @(
                [InstallerDiagnosticOutput]::new(-11, [Console]::Out),
                [InstallerDiagnosticOutput]::new(-12, [Console]::Error)
            )
        }
        return $true
    } catch {
        $script:InstallerDiagnosticFallbackNativeFailed = $true
        $env:COPILOT_EXTENSIONS_DIAGNOSTICS_PRESENTATION_MISSING = '1'
        return $false
    }
}
function Write-InstallerDiagnostic { param($Message) }
function Complete-InstallerDiagnostics { param($ExitCode) }
function New-InstallerDiagnosticCapture { return $null }
function Save-InstallerDiagnosticCapture { param($Capture) }
function Wait-InstallerDiagnosticChild { param($Process, $Capture, $Seconds) return $Process.WaitForExit($Seconds * 1000) }
function Receive-InstallerDiagnosticCapture { param($Process, $Capture, [switch]$Final) return 0 }
function Reset-InstallerDiagnosticPresentationOutputs {
    $script:InstallerDiagnosticFallbackOutputs = @()
    return (Initialize-InstallerDiagnosticFallbackOutputs)
}
function Write-InstallerDiagnosticPresentation {
    param([string]$Message, [switch]$ErrorChannel)
    if ([string]::IsNullOrEmpty($Message)) { return }
    $redirected = if ($ErrorChannel) { [Console]::IsErrorRedirected } else { [Console]::IsOutputRedirected }
    if (-not $redirected) {
        try {
            $destination = if ($ErrorChannel) { [Console]::Error } else { [Console]::Out }
            $destination.Write($Message)
            $destination.Flush()
        } catch { $env:COPILOT_EXTENSIONS_DIAGNOSTICS_PRESENTATION_MISSING = '1' }
        return
    }
    if (-not (Initialize-InstallerDiagnosticFallbackOutputs)) { return }
    $index = if ($ErrorChannel) { 1 } else { 0 }
    $output = $script:InstallerDiagnosticFallbackOutputs[$index]
    $clock = [Diagnostics.Stopwatch]::StartNew()
    for ($offset = 0; $offset -lt $Message.Length; $offset += 8192) {
        if ($clock.ElapsedMilliseconds -ge 50) {
            $output.Disable('presentation-deadline')
            break
        }
        $count = [Math]::Min(8192, $Message.Length - $offset)
        $characters = $Message.Substring($offset, $count).ToCharArray()
        $output.Add($characters, $characters.Length, $false)
        do {
            $output.Pump()
            if ($output.Pending -eq 0 -or $output.Loss) { break }
            if ($clock.ElapsedMilliseconds -ge 50) {
                $output.Disable('presentation-deadline')
                break
            }
            Start-Sleep -Milliseconds 1
        } while ($true)
        if ($output.Loss) { break }
    }
    if ($output.Loss) { $env:COPILOT_EXTENSIONS_DIAGNOSTICS_PRESENTATION_MISSING = '1' }
}
$script:InstallerDiagnosticPipeReady = $false
try {
    . (Join-Path $PSScriptRoot 'installer-diagnostics.ps1')
    Initialize-InstallerDiagnostics 'agent-worktrees'
} catch {
    $env:COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING = '1'
    Write-InstallerDiagnosticPresentation ('WARNING: installer diagnostics unavailable; continuing with missing diagnostics.' + [Environment]::NewLine) -ErrorChannel
}
trap {
    Write-InstallerDiagnostic $_.Exception.Message
    break
}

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
        $InstallSource -or $Action -notin @('install', 'update', 'provision', 'repair')) {
        throw 'Closed wheels require profile, directory, Python and UV for an independent installation'
    }
    $BootstrapPython = $WheelPython
}


$NativeScriptRoot = $PSScriptRoot
if ($Action -eq 'publish-runtime-helpers' -and
    [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT -and
    $PSVersionTable.PSVersion.Major -ge 6 -and
    -not $NativeScriptRoot.StartsWith('\\?\')) {
    $NativeScriptRoot = if ($NativeScriptRoot.StartsWith('\\')) {
        '\\?\UNC\' + $NativeScriptRoot.Substring(2)
    } else { '\\?\' + $NativeScriptRoot }
}

if ($RuntimeOnly -and (
    $Action -notin @('install', 'update') -or $PSBoundParameters.ContainsKey('ProjectName')
)) {
    throw '-RuntimeOnly requires install/update without -ProjectName.'
}

# Keep native staging and the updater on the same declared installation budget.
$script:InstallerWatchdogDefaultApplied = $false
if (-not $env:AGENT_WORKTREES_INSTALL_DEADLINE_SEC -and -not $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC) { $env:AGENT_WORKTREES_INSTALL_DEADLINE_SEC = '900'; $script:InstallerWatchdogDefaultApplied = $true }
if ($InstallSource -and $Action -notin @('install', 'update', 'provision', 'repair')) {
    throw '-InstallSource selects only installation, update, provisioning or independent repair.'
}
if ($PSBoundParameters.ContainsKey('InputTimeout') -and -not ($InstallSource -or $WheelProfile)) {
    throw '-InputTimeout requires an explicit installation input.'
}

function Resolve-InstallerProjectName {
    param([AllowEmptyString()][string]$Name)
    if (-not $Name -and (Get-Location).Path -match '[\\/]([^\\/]+)$') {
        $cwdName = $Matches[1]
        if ($cwdName -ne 'agent-worktrees') {
            $candidateConf = Join-Path $env:USERPROFILE ".$cwdName\config.yaml"
            if (Test-Path $candidateConf) { $Name = $cwdName }
        }
    }
    return $Name
}

if ($env:COPILOT_EXTENSIONS_HUMAN_UTF8 -eq '1') {
    [void](Reset-InstallerDiagnosticPresentationOutputs)
}

if ($env:COPILOT_EXTENSIONS_HUMAN_UTF8 -eq '1' -and
    $env:COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING -eq '0') {
    Write-InstallerDiagnosticPresentation ("Installer diagnostics: $env:COPILOT_EXTENSIONS_DIAGNOSTICS_DIRECTORY" + [Environment]::NewLine) -ErrorChannel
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

$script:PythonRuntimeManifestPublished = $false
. (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')
. (Join-Path $PSScriptRoot 'source-runtime.ps1')

if ($BootstrapPython) {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $OutputEncoding = [Console]::OutputEncoding
}

function ConvertTo-NativeArgument {
    param([AllowEmptyString()][string]$Value)

    if ($null -eq $Value) { $Value = '' }
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }

    $builder = [Text.StringBuilder]::new()
    [void]$builder.Append('"')
    $backslashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') {
            $backslashes += 1
            continue
        }
        if ($character -eq '"') {
            [void]$builder.Append(('\' * (($backslashes * 2) + 1)))
            [void]$builder.Append('"')
            $backslashes = 0
            continue
        }
        if ($backslashes) {
            [void]$builder.Append(('\' * $backslashes))
            $backslashes = 0
        }
        [void]$builder.Append($character)
    }
    if ($backslashes) {
        [void]$builder.Append(('\' * ($backslashes * 2)))
    }
    [void]$builder.Append('"')
    return $builder.ToString()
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

$InstallDirSpecified = [bool]$InstallDir
if ($InstallDir) {
    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    $PSBoundParameters['InstallDir'] = $InstallDir
} else {
    $InstallDir = Join-Path $env:USERPROFILE '.agent-worktrees'
}
$ContextualInstall = [bool]$env:COPILOT_EXTENSIONS_CONTEXT
if ($Action -eq 'uninstall' -and -not $ContextualInstall -and -not $ProjectName) {
    $ProjectName = Resolve-InstallerProjectName -Name $ProjectName
    if ($ProjectName) { $PSBoundParameters['ProjectName'] = $ProjectName }
}
if ($ProvisionMissingRuntime -and (
    $Action -ne 'update' -or $ContextualInstall -or -not $InstallDirSpecified -or
    -not $env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE
)) {
    throw 'Missing-runtime provisioning requires an admitted legacy update with an explicit installation root.'
}
if ($Action -eq 'publish-runtime-helpers' -and (
    -not $env:COPILOT_PLUGIN_STAGED_FROM -or -not $env:COPILOT_PLUGIN_INSTALL_STAGED -or
    (-not $ContextualInstall -and -not $env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE)
)) {
    throw 'Helper publication requires its existing admitted lifecycle.'
}
# agent-worktrees:first-use-driver-nonblocking-v1
# === command-lifecycle: admission before staging ===
if ($Action -in @('install', 'update', 'provision', 'stamp', 'uninstall', 'repair', 'dev', 'dev-release', 'publish-runtime-helpers')) {
    $admissionProject = if ($env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT -and
        $env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE) {
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT)
    } elseif ($env:COPILOT_PROJECT_DIR) {
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $env:COPILOT_PROJECT_DIR)
    } else { $ExecutionContext.SessionState.Path.CurrentFileSystemLocation.ProviderPath }
    $env:COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT = $admissionProject
    $nativeDriverRequired = $Action -in @(
        'install', 'update', 'provision', 'stamp', 'repair', 'dev', 'dev-release', 'uninstall'
    ) -and $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ne '1'
    $minimumAdmissionMinor = if ($nativeDriverRequired -and $Action -ne 'stamp') { 11 } else { 10 }
    $admissionRequirement = "Python 3.$minimumAdmissionMinor+"
    $admissionProbe = @'
import json,sys
from pathlib import Path
if sys.version_info < (3,int(sys.argv[1])):
    raise SystemExit(1)
if sys.argv[2] == 'uninstall':
    root = Path(sys.argv[3]).absolute()
    boundaries = (root, root.resolve())
    for value in (sys.argv[4], sys.executable, sys.prefix, sys.base_prefix,
                  sys.exec_prefix, sys.base_exec_prefix,
                  getattr(sys, '_base_executable', sys.executable)):
        path = Path(value).absolute()
        assert all(not candidate.is_relative_to(boundary)
                   for candidate in (path, path.resolve(strict=True)) for boundary in boundaries)
print(json.dumps(sys.executable, ensure_ascii=True))
'@
    $invokeAdmissionPython = {
        param([string]$Candidate, [string[]]$Arguments, [ref]$ErrorOutput, [switch]$StreamOutput)
        if ([IO.Path]::GetExtension($Candidate) -eq '.ps1') {
            $quoted = @($Candidate) + $Arguments | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }
            $command = '& ' + ($quoted -join ' ') + '; exit $LASTEXITCODE'
            $Arguments = @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', $command)
            $Candidate = (Get-Process -Id $PID).Path
        }
        if ($StreamOutput) {
            Invoke-Hidden -FilePath $Candidate -ArgList $Arguments -StreamOutput
        } else {
            Invoke-Hidden -FilePath $Candidate -ArgList $Arguments -ErrorOutput $ErrorOutput
        }
    }
    $probeAdmissionPython = {
        param([string]$Candidate, [string[]]$Prefix = @())
        $previousErrorAction = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $probeError = ''
            $output = & $invokeAdmissionPython -Candidate $Candidate -ErrorOutput ([ref]$probeError) `
                -Arguments (@($Prefix) + @('-I', '-S', '-B', '-X', 'utf8', '-c',
                    $admissionProbe, [string]$minimumAdmissionMinor, $Action, $InstallDir, $Candidate))
            $code = $LASTEXITCODE
        } catch {
            return $null
        } finally {
            $ErrorActionPreference = $previousErrorAction
        }
        if ($code -ne 0) { return $null }
        try {
            $resolved = ConvertFrom-Json -InputObject ($output -join "`n") -ErrorAction Stop
        } catch {
            return $null
        }
        if ($resolved -is [string] -and $resolved -and [IO.Path]::IsPathRooted($resolved) -and
            [IO.File]::Exists($resolved)) {
            return $resolved
        }
        return $null
    }
    $admissionPayload = if ($Action -eq 'publish-runtime-helpers') {
        Split-Path -Parent $NativeScriptRoot
    } else {
        (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    }
    $admissionSource = if ($env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE -and
        $env:COPILOT_PLUGIN_STAGED_FROM -and
        (($PSScriptRoot -replace '\\', '/') -notmatch '/\.copilot/installed-plugins/')) {
        $env:COPILOT_PLUGIN_STAGED_FROM
    } else { $admissionPayload }
    if (-not $ContextualInstall -and -not $env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE) {
        $env:COPILOT_PLUGIN_STAGED_FROM = $null
    }
    $admissionPython = $null
    if ($BootstrapPython) {
        if (-not [IO.Path]::IsPathRooted($BootstrapPython) -or -not [IO.File]::Exists($BootstrapPython)) {
            throw 'The supplied bootstrap Python must be an existing absolute executable.'
        }
        $admissionPython = & $probeAdmissionPython -Candidate $BootstrapPython
        if (-not $admissionPython) {
            throw "The supplied bootstrap Python must be a working $admissionRequirement executable outside removable uninstall content."
        }
    } elseif (Test-Path -LiteralPath (Join-Path $admissionPayload 'scripts\bootstrap-python-launcher.txt')) {
        $selector = Join-Path $admissionPayload 'scripts\_bootstrap_python\select.ps1'
        if (-not (Test-Path -LiteralPath $selector -PathType Leaf)) {
            throw 'The declared command bootstrap selector is unavailable; update the owning payload.'
        }
        # An installer is an installation-authority context: unlike ordinary
        # commands it may prepare the declared managed Python, so a host whose
        # payload first declares it does not fail with managed-python-not-prepared.
        $selectedBootstrap = @(if ($Action -in @('uninstall', 'status', 'start', 'stop')) {
            & $selector
        } else {
            & $selector -Operation Prepare -TimeoutMilliseconds 600000
        }) | Where-Object { $_ } | Select-Object -Last 1
        $admissionPython = & $probeAdmissionPython -Candidate $selectedBootstrap
        if (-not $admissionPython) {
            throw "The declared uv-managed bootstrap Python must be a working $admissionRequirement executable outside removable uninstall content."
        }
    }
    $admissionLauncher = if (-not $admissionPython -and $Action -ne 'uninstall') {
        Get-Command py -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
    } else { $null }
    if ($admissionLauncher) {
        $admissionPython = & $probeAdmissionPython -Candidate $admissionLauncher.Source -Prefix @('-3')
        if (-not $admissionPython) {
            $inventoryPreviousErrorAction = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                $inventoryError = ''
                $inventoryOutput = & $invokeAdmissionPython -Candidate $admissionLauncher.Source `
                    -Arguments @('-0') -ErrorOutput ([ref]$inventoryError)
                $inventory = @($inventoryOutput, $inventoryError)
                $inventoryCode = $LASTEXITCODE
            } catch {
                $inventory = @()
                $inventoryCode = 1
            } finally {
                $ErrorActionPreference = $inventoryPreviousErrorAction
            }
            if ($inventoryCode -eq 0) {
                foreach ($entry in (($inventory -join "`n") -split '\r?\n')) {
                    if ([string]$entry -match '^\s*(-(?:V:)?[^\s*]+)(?:\s|\*|$)') {
                        $selector = $Matches[1]
                        $admissionPython = & $probeAdmissionPython -Candidate $admissionLauncher.Source -Prefix @($selector)
                        if ($admissionPython) { break }
                    }
                }
            }
        }
    }
    if (-not $admissionPython) {
        foreach ($name in @('python3', 'python')) {
            foreach ($candidate in @(Get-Command $name -All -CommandType Application -ErrorAction SilentlyContinue)) {
                if ($candidate.Source -match '[\\/]WindowsApps[\\/]') { continue }
                $admissionPython = & $probeAdmissionPython -Candidate $candidate.Source
                if ($admissionPython) { break }
            }
            if ($admissionPython) { break }
        }
    }
    if (-not $admissionPython -and $Action -eq 'uninstall') {
        foreach ($launcher in @(Get-Command py -All -CommandType Application -ErrorAction SilentlyContinue |
                Where-Object { $_.Source -notmatch '[\\/]WindowsApps[\\/]' })) {
            $listingPreference = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                $listingError = ''
                $listed = @(& $invokeAdmissionPython -Candidate $launcher.Source `
                    -Arguments @('-0p') -ErrorOutput ([ref]$listingError))
                $listingCode = $LASTEXITCODE
            } catch {
                $listed = @()
                $listingCode = 1
            } finally { $ErrorActionPreference = $listingPreference }
            if ($listingCode -ne 0) { continue }
            foreach ($entry in [regex]::Matches(($listed -join "`n"),
                    '(?m)([A-Za-z]:[\\/].*python(?:[0-9.]*)?\.exe)"?\s*$')) {
                $candidate = $entry.Groups[1].Value
                if (-not [IO.File]::Exists($candidate)) { continue }
                $admissionPython = & $probeAdmissionPython -Candidate $candidate
                if ($admissionPython) { break }
            }
            if ($admissionPython) { break }
        }
    }
    if (-not $admissionPython) { throw "Attributable runtime admission requires an existing $admissionRequirement executable outside removable uninstall content." }
    if ($nativeDriverRequired) {
        $driverArguments = @(
            '-I', '-S', '-B', '-X', 'utf8', (Join-Path $admissionPayload 'scripts\runtime_install_driver.py'),
            '--payload', $admissionPayload, '--root', $InstallDir,
            '--shell', (Get-Process -Id $PID).Path, '--action', $Action.ToLowerInvariant()
        )
        if ($ProjectName) { $driverArguments += @('--project-name', $ProjectName) }
        if ($RuntimeOnly) { $driverArguments += '--runtime-only' }
        if ($BootstrapPython) { $driverArguments += @('--bootstrap-python', $BootstrapPython) }
        if ($InstallSource) { $driverArguments += @('--install-source', $InstallSource) }
        if ($WheelProfile) {
            $driverArguments += @('--wheel-profile', $WheelProfile, '--wheel-directory', $WheelDirectory,
                '--wheel-python', $WheelPython, '--wheel-uv', $WheelUv)
        }
        if ($PSBoundParameters.ContainsKey('InputTimeout')) {
            $driverArguments += @('--input-timeout', $InputTimeout.ToString([Globalization.CultureInfo]::InvariantCulture))
        }
        if ($RuntimeSourceDescriptor) { $driverArguments += @('--source-descriptor', $RuntimeSourceDescriptor) }
        if ($Owner) { $driverArguments += @('--owner', $Owner) }
        if ($Force) { $driverArguments += '--force' }
        if ($ZeroDowntime) { $driverArguments += '--zero-downtime' }
        if ($ProvisionMissingRuntime) { $driverArguments += '--provision-missing-runtime' }
        if ($RemoveConfig) { $driverArguments += '--remove-config' }
        $driverParticipant = $env:AGENT_WORKTREES_NATIVE_INSTALLATION -eq '1'
        if ($env:AGENT_WORKTREES_FIRST_USE_NO_WAIT -eq '1' -and -not $driverParticipant) {
            $driverArguments += '--fail-if-busy'
        }
        if ($env:AGENT_WORKTREES_FIRST_USE_NO_WAIT -eq '1' -and $env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT) {
            if ($env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT -ceq '::absent::') {
                $driverArguments += '--expect-no-snapshot'
            } else {
                $driverArguments += @('--selected-snapshot', $env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT)
            }
        }
        if ($driverParticipant) { $driverArguments += '--check-native' }
        $driverPreviousErrorAction = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $invokeAdmissionPython -Candidate $admissionPython -Arguments $driverArguments -StreamOutput
            $driverExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $driverPreviousErrorAction
        }
        if (-not $driverParticipant -or $driverExitCode -ne 0) {
            Complete-InstallerDiagnostics $driverExitCode
            exit $driverExitCode
        }
    }
    if (-not $ContextualInstall) {
        $admissionArgs = @(
            '-I', '-S', '-B', '-X', 'utf8', (Join-Path $admissionPayload 'scripts\command_binding.py'),
            '--payload-root', $admissionPayload, '--plugin-id', 'agent-worktrees',
            '--legacy-root', $InstallDir, '--source-payload-root', $admissionSource,
            '--project-root', $admissionProject
        )
        if ($RuntimeSourceDescriptor) { $admissionArgs += @('--source-descriptor', $RuntimeSourceDescriptor) }
        $admissionOperation = if ($Action -eq 'uninstall') { 'teardown' } else { 'publish' }
        if ($env:COPILOT_EXTENSIONS_COMMAND_LIFECYCLE) {
            & $invokeAdmissionPython -Candidate $admissionPython -StreamOutput -Arguments (
                $admissionArgs + @('--check-lifecycle', '--lifecycle-operation', $admissionOperation))
            if ($LASTEXITCODE -ne 0) {
                $admissionExit = $LASTEXITCODE
                Complete-InstallerDiagnostics $admissionExit
                exit $admissionExit
            }
        } else {
            $admissionForward = @()
            foreach ($key in $PSBoundParameters.Keys) {
                $value = $PSBoundParameters[$key]
                if ($value -is [System.Management.Automation.SwitchParameter]) {
                    if ($value.IsPresent) { $admissionForward += "-$key" }
                } else {
                    $admissionForward += "-$key"
                    $admissionForward += [string]$value
                }
            }
            if ($Action -eq 'stamp') { $admissionArgs += '--deferred-runtime' }
            elseif ($Action -eq 'uninstall') { $admissionArgs += '--teardown' }
            if ($Action -in @('install', 'update')) {
                $admissionArgs += @('--human-operation', $Action.ToLowerInvariant())
            }
            $admissionPreviousErrorAction = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                & $invokeAdmissionPython -Candidate $admissionPython -StreamOutput -Arguments (
                    $admissionArgs + @('--run-lifecycle', '--',
                        (Get-Process -Id $PID).Path, '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                        '-File', $PSCommandPath) + $admissionForward)
                $admissionExitCode = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $admissionPreviousErrorAction
            }
            Complete-InstallerDiagnostics $admissionExitCode
            exit $admissionExitCode
        }
    }
}
# === end command-lifecycle: admission before staging ===
$RuntimeInputPlugin = if (
    $env:COPILOT_PLUGIN_INSTALL_STAGED -eq 'context-install' -and
    $env:AGENT_WORKTREES_RUNTIME_INPUTS
) {
    [IO.Path]::GetFullPath($env:AGENT_WORKTREES_RUNTIME_INPUTS)
} else {
    (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
}
if ($ContextualInstall) {
    Set-Location -LiteralPath $env:USERPROFILE
    [IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
    if ($Action -notin @('install', 'update', 'status', 'repair', 'dev', 'dev-release', 'publish-runtime-helpers')) {
        Write-Error "Structured installation context does not support action '$Action'."
        exit 1
    }
    if (-not $InstallDirSpecified) {
        Write-Error 'Structured installation context requires -InstallDir.'
        exit 1
    }
    $contextPath = [IO.Path]::GetFullPath($env:COPILOT_EXTENSIONS_CONTEXT)
    if (-not (Test-Path -LiteralPath $contextPath -PathType Leaf)) {
        Write-Error 'Structured installation context is unavailable.'
        exit 1
    }
    $contextPayload = if ($env:COPILOT_PLUGIN_STAGED_FROM -and
        (($PSScriptRoot -replace '\\', '/') -notmatch '/\.copilot/installed-plugins/')) {
        [IO.Path]::GetFullPath($env:COPILOT_PLUGIN_STAGED_FROM)
    } else {
        (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    }
    $contextHelper = Join-Path $PSScriptRoot 'installation-context\installation-context.ps1'
    if (-not (Test-Path -LiteralPath $contextHelper -PathType Leaf)) {
        Write-Error 'Installation-context validator is unavailable.'
        exit 1
    }
    $contextPortableHelper = Join-Path $NativeScriptRoot 'installation-context\installation_context.py'
    if ($BootstrapPython -and -not (Test-Path -LiteralPath $contextPortableHelper -PathType Leaf)) {
        Write-Error 'Portable installation-context validator is unavailable.'
        exit 1
    }
    function Invoke-InstallerContextQuery {
        param([hashtable]$Query, [switch]$ValidateStatus)
        if (-not $BootstrapPython) {
            if ($ValidateStatus) { throw 'Paired context reads require an explicit interpreter.' }
            & $contextHelper @Query
            return
        }
        $flags = @{
            Context = '--context'
            DurableHome = '--durable-home'
            ExpectedPluginId = '--expected-plugin-id'
            ExpectedPayloadRoot = '--expected-payload-root'
            PayloadRoot = '--payload-root'
            PluginId = '--plugin-id'
            LegacyRoot = '--legacy-root'
        }
        $reader = if ($ValidateStatus) {
            Join-Path $NativeScriptRoot 'read_installation_context.py'
        } else { $contextPortableHelper }
        if (-not [IO.File]::Exists($reader)) { throw 'Portable installation-context reader is unavailable.' }
        $nativeArguments = @('-I', '-S', '-B', '-X', 'utf8', $reader)
        if (-not $ValidateStatus) { $nativeArguments += $Query.Action }
        foreach ($key in $Query.Keys) {
            if ($key -eq 'Action') { continue }
            if (-not $flags.ContainsKey($key)) { throw "Unknown installation-context query field: $key" }
            $nativeArguments += @($flags[$key], [string]$Query[$key])
        }
        $nativeError = ''
        $document = Invoke-Hidden -FilePath $BootstrapPython -ArgList $nativeArguments -ErrorOutput ([ref]$nativeError)
        if ($nativeError) { Write-InstallerDiagnosticPresentation $nativeError -ErrorChannel }
        if (-not [string]::IsNullOrEmpty($document)) { return $document }
    }
    $contextDurableHome = $contextPath
    1..5 | ForEach-Object {
        $contextDurableHome = Split-Path -Parent $contextDurableHome
    }
    $hostExe = (Get-Process -Id $PID).Path
    $contextValidationArgs = @{
        Action = 'validate'
        Context = $contextPath
        DurableHome = $contextDurableHome
        ExpectedPluginId = 'agent-worktrees'
        ExpectedPayloadRoot = $contextPayload
    }
    $contextStatusArgs = @{
        Action = 'status'
        PayloadRoot = $contextPayload
        PluginId = 'agent-worktrees'
        LegacyRoot = (Join-Path $env:USERPROFILE '.agent-worktrees')
        Context = $contextPath
        DurableHome = $contextDurableHome
    }
    if ($BootstrapPython) {
        $pairJson = Invoke-InstallerContextQuery $contextStatusArgs -ValidateStatus
        $pairExitCode = $LASTEXITCODE
        if ($pairExitCode -ne 0) {
            try {
                $failedPair = $pairJson | ConvertFrom-Json -ErrorAction Stop
                if ($failedPair.failedAction -notin @('validate', 'status')) {
                    throw 'The failed context query is unknown.'
                }
            } catch {
                Write-Error 'Installation-context reader returned invalid failure output.'
                exit 1
            }
            if ($failedPair.failedAction -eq 'status') {
                Write-Error 'Installation governance could not be resolved.'
                exit 1
            }
            exit $pairExitCode
        }
        try {
            $pair = $pairJson | ConvertFrom-Json -ErrorAction Stop
            if ($pair.validate -isnot [string] -or $pair.status -isnot [string]) {
                throw 'Paired context responses must be JSON strings.'
            }
            $validatedJson = $pair.validate
            $initialStatusJson = $pair.status
        } catch {
            Write-Error 'Installation-context reader returned invalid output.'
            exit 1
        }
    } else {
        $validatedJson = Invoke-InstallerContextQuery $contextValidationArgs
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    try {
        $validatedContext = $validatedJson | ConvertFrom-Json
        $validatedRoot = (Resolve-Path -LiteralPath (
            [IO.Path]::GetFullPath([string]$validatedContext.pluginRoot)
        )).Path
        $InstallDir = (Resolve-Path -LiteralPath $InstallDir).Path
    } catch {
        Write-Error 'Installation-context validator returned invalid output.'
        exit 1
    }
    if ($validatedRoot -ne $InstallDir) {
        Write-Error '-InstallDir does not match validated installation context.'
        exit 1
    }
    $contextStatusJson = if ($BootstrapPython) {
        @($initialStatusJson)
    } else {
        @(Invoke-InstallerContextQuery $contextStatusArgs)
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Error 'Installation governance could not be resolved.'
        exit 1
    }
    try {
        $contextStatus = ($contextStatusJson -join "`n") | ConvertFrom-Json
    } catch {
        Write-Error 'Installation governance returned invalid output.'
        exit 1
    }
    if (
        [string]$contextStatus.actualMode -cne 'namespaced' -or
        (
            (
                [string]$contextStatus.status -cne 'ready' -or
                [string]$contextStatus.reason -cne 'namespaced-active'
            ) -and
            [string]$contextStatus.status -cne 'deactivation-required'
        ) -or
        [string]$contextStatus.runtimeRoot -cne $InstallDir -or
        [string]$contextStatus.context -cne $contextPath
    ) {
        Write-Error 'Installation governance does not authorize this context runtime.'
        exit 1
    }
    $contextActivationGeneration = [string]$contextStatus.activationGeneration
    $contextNamespaceGeneration = [string]$validatedContext.namespaceGeneration
    $contextInstallGeneration = [string]$validatedContext.generation
    if ([string]$contextStatus.installGeneration -cne $contextInstallGeneration) {
        Write-Error 'Installation receipt generation does not match governance.'
        exit 1
    }

    function Assert-ContextPublication {
        if ($env:COPILOT_EXTENSIONS_RUNTIME_PUBLICATION) {
            if (-not $BootstrapPython) {
                throw 'Runtime publication management requires explicit -BootstrapPython.'
            }
            $managementHelper = Join-Path $NativeScriptRoot 'installation-context\installation_context.py'
            $managementJson = @(& $BootstrapPython -I -S -B -X utf8 $managementHelper probe-management-publication `
                --context $contextPath --durable-home $contextDurableHome `
                --payload-root $contextPayload --plugin-id agent-worktrees `
                --legacy-root (Join-Path $env:USERPROFILE '.agent-worktrees'))
            if ($LASTEXITCODE -ne 0) {
                throw 'Runtime publication management custody was refused.'
            }
            $management = ($managementJson -join "`n") | ConvertFrom-Json -ErrorAction Stop
            if ($management.managementPublication -isnot [bool] -or
                -not $management.managementPublication -or
                [string]$management.runtimeRoot -cne $InstallDir) {
                throw 'Runtime publication management returned an invalid decision.'
            }
            return
        }
        $publicationArgs = $contextStatusArgs.Clone()
        $publicationArgs.Action = 'probe-plugin-publication'
        $publicationJson = @(Invoke-InstallerContextQuery $publicationArgs)
        $publicationExit = $LASTEXITCODE
        try {
            $publication = ($publicationJson -join "`n") | ConvertFrom-Json -ErrorAction Stop
        } catch {
            throw 'Runtime publication probe returned an invalid decision.'
        }
        if ($publicationExit -ne 0 -or
            $publication.deployment.allowPluginPublication -isnot [bool] -or
            -not $publication.deployment.allowPluginPublication -or
            [string]$publication.runtimeRoot -cne $InstallDir) {
            throw ("Runtime publication refused: " + ($publicationJson -join ' ') +
                ' Use explicit installation management to install or repair this runtime.')
        }
    }
    if ($Action -ne 'status') { Assert-ContextPublication }

    function Test-ContextGovernanceUnchanged {
        $currentJson = @(Invoke-InstallerContextQuery $contextStatusArgs)
        if ($LASTEXITCODE -ne 0) { return $false }
        try {
            $current = ($currentJson -join "`n") | ConvertFrom-Json
        } catch {
            return $false
        }
        $currentValidationJson = Invoke-InstallerContextQuery $contextValidationArgs
        if ($LASTEXITCODE -ne 0) { return $false }
        try {
            $currentValidated = $currentValidationJson | ConvertFrom-Json
        } catch {
            return $false
        }
        return (
            [string]$current.status -ceq [string]$contextStatus.status -and
            [string]$current.reason -ceq [string]$contextStatus.reason -and
            [string]$current.actualMode -ceq 'namespaced' -and
            [string]$current.runtimeRoot -ceq $InstallDir -and
            [string]$current.context -ceq $contextPath -and
            [string]$current.activationGeneration -ceq $contextActivationGeneration -and
            [string]$current.installGeneration -ceq $contextInstallGeneration -and
            [string]$currentValidated.namespaceGeneration -ceq
                $contextNamespaceGeneration -and
            [string]$currentValidated.generation -ceq $contextInstallGeneration
        )
    }

    # The standard self-stage block is byte-identical across plugins and uses
    # the legacy root. Context cell paths are already deep enough to exceed the
    # Windows legacy path limit once a copied payload and vendored build tree
    # are nested below them, so use one shallow temp staging root instead.
    # Only a relocated context child may skip attributable staging.
    if ($env:COPILOT_PLUGIN_INSTALL_STAGED -ne 'context-install' -or
        (($PSScriptRoot -replace '\\', '/') -match '/\.copilot/installed-plugins/')) {
        Set-Location -LiteralPath $env:USERPROFILE
        [System.IO.Directory]::SetCurrentDirectory($env:USERPROFILE)
        $contextStageRoot = Join-Path (
            Join-Path ([IO.Path]::GetTempPath()) 'copilot-extensions-install'
        ) 'agent-worktrees'
        $contextStage = Join-Path $contextStageRoot (
            (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfff') + "-$PID"
        )
        # Preserve ../../libs references in a self-contained context stage.
        $contextPluginsStage = Join-Path $contextStage 'plugins'
        New-Item -ItemType Directory -Force -Path $contextPluginsStage | Out-Null
        $contextInputPayload = if ($Action -in @('repair', 'dev', 'dev-release')) {
            $RuntimeInputPlugin
        } else { $contextPayload }
        $contextStagedPayload = Join-Path $contextPluginsStage (Split-Path -Leaf $contextInputPayload)
        Copy-InstallerStageDirectory $contextInputPayload $contextStagedPayload
        $contextCanonicalLibs = Join-Path $contextInputPayload '..\..\libs'
        if (Test-Path -LiteralPath $contextCanonicalLibs -PathType Container) {
            $contextIndirected = @(
                Get-Item -LiteralPath $contextCanonicalLibs -Force
                Get-ChildItem -LiteralPath $contextCanonicalLibs -Recurse -Force
            ) | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }
            if ($contextIndirected) {
                throw 'Canonical context dependencies contain symbolic links or reparse points.'
            }
            Copy-Item -LiteralPath $contextCanonicalLibs `
                -Destination (Join-Path $contextStage 'libs') -Recurse -ErrorAction Stop
        }
        $contextStagedEntry = Join-Path (
            Join-Path $contextStagedPayload 'scripts'
        ) (Split-Path -Leaf $PSCommandPath)
        Get-ChildItem $contextStageRoot -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -ne $contextStage } |
            ForEach-Object {
                $ownerPid = 0
                if ($_.Name -match '-(\d+)$') {
                    [void][int]::TryParse($Matches[1], [ref]$ownerPid)
                }
                $ownerAlive = $false
                if ($ownerPid -gt 0) {
                    $ownerAlive = [bool](
                        Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
                    )
                }
                if (-not $ownerAlive) {
                    try {
                        Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction Stop
                    } catch {}
                }
            }
        $contextForward = @()
        foreach ($key in $PSBoundParameters.Keys) {
            $value = $PSBoundParameters[$key]
            if ($value -is [System.Management.Automation.SwitchParameter]) {
                if ($value.IsPresent) { $contextForward += "-$key" }
            } else {
                $contextForward += "-$key"
                $contextForward += [string]$value
            }
        }
        $env:COPILOT_PLUGIN_INSTALL_STAGED = 'context-install'
        $env:COPILOT_PLUGIN_STAGED_FROM = $contextPayload
        $env:AGENT_WORKTREES_RUNTIME_INPUTS = $RuntimeInputPlugin
        $contextDeadline = 480
        $contextDeadlineRaw = $env:AGENT_WORKTREES_INSTALL_DEADLINE_SEC
        if (-not $contextDeadlineRaw) {
            $contextDeadlineRaw = $env:COPILOT_PLUGIN_INSTALL_DEADLINE_SEC
        }
        if ($contextDeadlineRaw) {
            $parsedContextDeadline = 0
            $parsedContextDeadlineOk = [int]::TryParse(
                [string]$contextDeadlineRaw,
                [ref]$parsedContextDeadline
            )
            if ($parsedContextDeadlineOk) {
                $contextDeadline = $parsedContextDeadline
            }
        }
        $contextArguments = @(
            '-NoProfile',
            '-ExecutionPolicy',
            'Bypass',
            '-File',
            $contextStagedEntry
        ) + $contextForward
        $contextCapture = New-InstallerDiagnosticCapture -Piped
        $contextStart = [Diagnostics.ProcessStartInfo]::new()
        $contextStart.FileName = $hostExe
        if ($contextStart.PSObject.Properties.Name -contains 'ArgumentList') {
            foreach ($argument in $contextArguments) {
                [void]$contextStart.ArgumentList.Add([string]$argument)
            }
        } else {
            $contextStart.Arguments = (($contextArguments | ForEach-Object {
                ConvertTo-NativeArgument ([string]$_)
            }) -join ' ')
        }
        $contextStart.WorkingDirectory = $env:USERPROFILE
        $contextStart.UseShellExecute = $false
        $contextStart.CreateNoWindow = $true
        $contextStart.RedirectStandardOutput = $true
        $contextStart.RedirectStandardError = $true
        $contextChild = [Diagnostics.Process]::Start($contextStart)
        if (-not $contextChild) {
            Write-Error 'Context installer child could not be started.'
            exit 1
        }
        $null = $contextChild.Handle
        $contextFallbackStdout = $null
        $contextFallbackStderr = $null
        if (-not $script:InstallerDiagnosticPipeReady) {
            # Preserve the existing producer contract when logging is unavailable.
            # Start both drains together, but never await descendant EOF.
            $contextFallbackStdout = $contextChild.StandardOutput.ReadToEndAsync()
            $contextFallbackStderr = $contextChild.StandardError.ReadToEndAsync()
        }
        $contextWaitSeconds = if ($contextDeadline -gt 0) { $contextDeadline } else { 10 }
        $contextExited = Wait-InstallerDiagnosticChild $contextChild $contextCapture $contextWaitSeconds
        if (
            $contextDeadline -gt 0 -and
            -not $contextExited
        ) {
            try {
                & taskkill.exe /PID $contextChild.Id /T /F 2>&1 | Out-Null
            } catch {}
            try {
                Stop-Process -Id $contextChild.Id -Force -ErrorAction SilentlyContinue
            } catch {}
            try {
                Add-Content -LiteralPath (
                    Join-Path $InstallDir 'reconcile.err.log'
                ) -Value (
                    (
                        "[{0}] WATCHDOG-KILL agent-worktrees context install " +
                        "exceeded {1}s deadline (child pid {2}); killed tree. " +
                        "Stage: {3}"
                    ) -f
                    ((Get-Date).ToUniversalTime().ToString('s') + 'Z'),
                    $contextDeadline,
                    $contextChild.Id,
                    $contextStage
                )
            } catch {}
            $contextExitCode = 124
        } else {
            if ($contextDeadline -le 0) {
                if (-not $contextExited) {
                    throw "Context installer child teardown is unsettled; retaining stage: $contextStage"
                }
            }
            $contextExitCode = $contextChild.ExitCode
        }
        $contextChild.WaitForExit()
        $null = Receive-InstallerDiagnosticCapture $contextChild $contextCapture -Final
        Save-InstallerDiagnosticCapture $contextCapture
        if ($contextFallbackStdout -and $contextFallbackStdout.IsCompleted) {
            try { Write-InstallerDiagnosticPresentation ($contextFallbackStdout.GetAwaiter().GetResult()) } catch {}
        }
        if ($contextFallbackStderr -and $contextFallbackStderr.IsCompleted) {
            try { Write-InstallerDiagnosticPresentation ($contextFallbackStderr.GetAwaiter().GetResult()) -ErrorChannel } catch {}
        }
        Complete-InstallerDiagnostics $contextExitCode
        Remove-Item -LiteralPath $contextStage -Recurse -Force -ErrorAction SilentlyContinue
        exit $contextExitCode
    }
}

function Invoke-NativeRuntimeRemoval {
    param([switch]$Check)
    $arguments = @($driverArguments | Where-Object { $_ -ne '--check-native' })
    $arguments += if ($Check) { '--check-removal' } else { '--remove-runtime' }
    $removalError = ''
    $output = & $invokeAdmissionPython -Candidate $admissionPython -Arguments $arguments `
        -ErrorOutput ([ref]$removalError)
    if ($removalError) { [Console]::Error.Write($removalError) }
    if ($LASTEXITCODE -ne 0) { throw 'Native Worktrees removal refused; see the owning request diagnostic.' }
    return $output
}

if ($Action -eq 'uninstall') {
    $uninstallArgs = @('-I', '-S', '-B', '-X', 'utf8',
        (Join-Path $PSScriptRoot 'uninstall-state.py'),
        '--payload-root', $admissionPayload, '--plugin-id', 'agent-worktrees',
        '--root', $InstallDir, '--shell', (Get-Process -Id $PID).Path,
        '--profile', (Join-Path $PSScriptRoot 'uninstall-profile.json'))
    if ($RemoveConfig) { $uninstallArgs += '--purge' }
    if ($ProjectName -and $ProjectName -ne 'agent-worktrees') {
        $uninstallArgs += @('--project-name', $ProjectName)
    }
    if ($nativeDriverRequired) {
        $uninstallPreflight = @(Invoke-NativeRuntimeRemoval -Check)
    } else {
        $uninstallError = ''
        $uninstallPreflight = @(& $invokeAdmissionPython -Candidate $admissionPython -Arguments (
            $uninstallArgs + @('--check', '--check-consumers')) -ErrorOutput ([ref]$uninstallError))
        if ($uninstallError) { [Console]::Error.Write($uninstallError) }
    }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $uninstallStatus = ($uninstallPreflight -join "`n") | ConvertFrom-Json -ErrorAction Stop
    if ($uninstallStatus.status -notin @('absent', 'ready')) {
        throw 'Finite uninstall returned an invalid admission decision.'
    }
    if ($uninstallStatus.status -eq 'absent' -and -not $RemoveConfig) {
        Write-Output ($uninstallPreflight -join "`n")
        exit 0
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

# #935: bound uv's per-request network wait so a hung index/download degrades to
# "failed + retryable" rather than wedging the install; the self-stage watchdog
# is the authoritative TOTAL bound, this just shortens single-request stalls.
if (-not $env:UV_HTTP_TIMEOUT) { $env:UV_HTTP_TIMEOUT = '60' }


# -- Load shared utilities ------------------------------------------------

. (Join-Path $PSScriptRoot 'service-utils.ps1')

function Write-Step { param([string]$Msg) Write-Host "  ...    $Msg" -ForegroundColor Cyan }

# -- Metadata -------------------------------------------------------------

$ServiceName     = 'Worktree Manager'
$BinDir          = Join-Path $InstallDir 'bin'
$LocalBin        = Join-Path $env:USERPROFILE '.local\bin'
$ScriptDir       = if ($Action -eq 'publish-runtime-helpers') {
    $NativeScriptRoot
} else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$PluginDir       = if ($Action -eq 'publish-runtime-helpers') {
    Split-Path -Parent $ScriptDir
} else { (Resolve-Path (Join-Path $ScriptDir '..')) }
$ServiceYamlPath = Join-Path $ScriptDir 'service.yaml'

# Legacy alias binstubs that earlier versions deployed into BinDir and/or
# LocalBin. Removed from source (commit 688d74e) because they collide with
# worktree-manager and duplicate `agent-worktrees <subcommand>`, but already
# deployed copies linger and cause confusion (e.g. invoking the flag-only
# `mark-complete` alias instead of `push-changes`/`finalize`). Pruned on every
# install/update; bare, .cmd and .ps1 variants are removed from both dirs.
$LegacyBinstubs = @(
    'mark-worktree-complete',
    'cleanup-worktrees',
    'mark-session-complete'
)

# RepoDir: detect from existing config, then CWD.
$RepoDir = $null

# Infer project name: explicit parameter > existing config matching CWD.
$ProjectName = if ($RuntimeOnly) { $null } else { Resolve-InstallerProjectName -Name $ProjectName }
# Don't auto-adopt the CWD repo -- project association is explicit.
# Runtime installs fine without a project name.
# Reserved-name guard: `agent-worktrees` is the runtime's own global command
# (the project-agnostic shim from bin/agent-worktrees.{ps1,cmd}, deployed by
# Deploy-GlobalBinstub), never a per-project launcher. Auto-inference above
# already never resolves to it, so reaching here means an EXPLICIT
# -ProjectName agent-worktrees was passed -- a genuine mistake worth warning
# about, since a project deploy would overwrite the global shims with
# self-`--project` binstubs. Never treat it as a project.
if ($ProjectName -eq 'agent-worktrees') {
    Write-ServiceWarn "Ignoring reserved runtime name 'agent-worktrees' as a project (global command is owned by the tool binstub)"
    $ProjectName = $null
}
$HasProject = [bool]$ProjectName

if ($HasProject) {
    $ProjectDir      = Join-Path $env:USERPROFILE ".$ProjectName"
    $WorktreesDir    = Join-Path $ProjectDir 'worktrees'

    # Detect repo dir from existing project config, then CWD
    $configPath_ = Join-Path $ProjectDir 'config.yaml'
    if (Test-Path $configPath_) {
        try {
            $cfgLines = Get-Content $configPath_ -Raw
            if ($cfgLines -match 'anchor:\s*(.+)') {
                $candidate = $Matches[1].Trim()
                if (Test-Path $candidate) { $RepoDir = $candidate }
            }
        } catch { }
    }
    if (-not $RepoDir -and (Test-Path (Join-Path (Get-Location) '.git'))) {
        $RepoDir = (Get-Location).Path
    }
} else {
    $ProjectDir   = $null
    $WorktreesDir = $null
}

$DeploySourcePaths = @('plugins/agent-worktrees/')
$InstallerRelPath  = 'plugins/agent-worktrees/scripts/install.ps1'


# Python runtime paths (shared across projects)
$LibDir   = Join-Path $InstallDir 'lib'
$VenvDir  = Join-Path $InstallDir '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'

# === install-contract:v3 versioned-venv (agent-worktrees: .venv-as-junction) ===
# Immutable per-version runtime (#581). Build the venv into versions/<version>
# and make the historical `.venv` path a junction into it, so the binstubs,
# wrappers, and deploy-manifest -- all of which reference `.venv` -- resolve
# through the link unchanged. agent-worktrees is a CLI (no daemon), so there is no
# running process to drain: a version bump builds a fresh slot and swaps the link.
# LinkDir/LinkPython is the stable `.venv` path; VenvDir/VenvPython is the
# versions/<v> slot (build + health-gate). ALWAYS versioned -- the env opt-out
# (COPILOT_EXT_NO_VERSIONED / AGENT_WORKTREES_VERSIONED) and the legacy in-place
# fork are retired; the code below reads neither var. scripts/versioned_runtime.py
# owns the swap + migration + gc.
$LinkDir          = $VenvDir
$LinkPython       = $VenvPython
$VersionedRuntime = $false
$SrcVersion       = $null
$SourceRuntimeIdentity = $null
$PackageVersion = $null
if ($true) {  # always versioned (junction-free marker model; COPILOT_EXT_NO_VERSIONED retired)
    $pyprojForVer = if ($PluginDir) { Join-Path $PluginDir 'pyproject.toml' } else { $null }
    if ($pyprojForVer -and (Test-Path -LiteralPath $pyprojForVer)) {
        $vl = Select-String -LiteralPath $pyprojForVer -Pattern '^\s*version\s*=' | Select-Object -First 1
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

function Invoke-VersionedActivateInner {
    param([ValidateSet('none', 'resolvers', 'wrappers')][string]$Publish = 'none')
    <# CLI (no daemon): health-gate the freshly-built slot, swap the stable `.venv`
       junction onto it (first migration moves a legacy real `.venv` aside), then
       gc old slots keeping current + the previous-good. Returns $false on failure
       so the caller can abort. No-op ($true) in legacy mode. #>
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { return $true }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = if (Test-Path -LiteralPath $VenvPython -PathType Leaf) { $VenvPython } else { $LinkPython }
    if (-not (Test-Path -LiteralPath $py -PathType Leaf)) {
        Write-ServiceErr "Runtime interpreter missing for versions/$SrcVersion -- refusing activation"
        return $false
    }
    # A bare `import agent_worktrees` is NOT a sufficient health check: the
    # `agent_worktrees` directory merely EXISTING makes it importable as a
    # PEP 420 namespace package even when it holds zero `.py` files (e.g. an
    # interrupted/partial `uv pip install` that never actually placed the
    # package). That false pass let a broken slot get marked complete and
    # activated with no working CLI. Importing the `__main__` submodule
    # instead forces Python to resolve a real `__main__.py` and walk its full
    # transitive import chain (config, project_state, the internal `libs/*`
    # packages, etc.), so a partial install that dropped any of those pieces
    # fails the gate here instead of silently activating.
    #
    # `import agent_worktrees.__main__` alone only exercises __main__'s EAGER
    # imports -- the CLI defers ~35 submodules behind `_LAZY_DISPATCH_TABLE`/
    # `_load_full_command_surface()`, so a slot missing one of those would
    # still pass and only fail on its first real invocation. Call
    # `_load_full_command_surface()` too so the completion marker means the
    # complete CLI is importable, not just its entry point.
    #
    # Run with `-I` (isolated mode: ignores PYTHONPATH/other PYTHON* env vars
    # AND excludes the working directory / script dir from sys.path) so a
    # stale checkout's `src` dir or another on-disk `agent_worktrees` copy
    # can't satisfy the import while $VenvPython points at the partial slot
    # under test -- the explicit PYTHONPATH clear below is kept as
    # defense-in-depth (matches the isolation already used by
    # Register-ProjectEntry and the package-stamping probe below).
    $prevEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $prevHealthPP = $env:PYTHONPATH
    $env:PYTHONPATH = $null
    $healthOut = & $VenvPython -I -c 'import agent_worktrees.__main__ as m; m._load_full_command_surface()' 2>&1
    $slotOk = ($LASTEXITCODE -eq 0)
    $env:PYTHONPATH = $prevHealthPP
    $ErrorActionPreference = $prevEAP
    if (-not $slotOk) {
        Write-ServiceErr "Fresh runtime slot failed its health gate (versions/$SrcVersion) -- not activating"
        if ($healthOut) { Write-ServiceErr "  $healthOut" }
        # Quarantine health readiness without erasing immutable completion
        # evidence. The resolver rejects the markerless slot; admission still
        # refuses rebuilding this numbered generation on the next run.
        $staleMarker = Join-Path $VenvDir '.install-complete.json'
        if (Test-Path -LiteralPath $staleMarker) {
            Move-Item -LiteralPath $staleMarker -Destination (Join-Path $VenvDir '.install-complete.failed.json') -Force -ErrorAction Stop
            Write-ServiceChanged "Quarantined completion marker (versions/$SrcVersion); repair requires a distinct generation"
        }
        return $false
    }
    # Determine the just-superseded slot by calling the CANONICAL resolver
    # (resolve-runtime.ps1) directly, rather than reimplementing its tiered
    # marker/last-known-good/newest-slot validity logic here: `current`/
    # reading last-known-good as raw strings only checks
    # for EMPTINESS, not whether the resolver actually considers that slot
    # valid/complete -- a nonempty but incomplete marker or last-known-good
    # value makes the resolver reject it and fall through to a further tier,
    # while this heuristic would have stopped at the first nonempty value and
    # protected the WRONG (or no) slot. Calling the resolver directly is
    # authoritative by construction: it IS the exact code path a real
    # resolve()/launch would use, so whatever slot it returns here is exactly
    # what a plan resolved moments earlier would have pinned.
    #
    # MUST run BEFORE Invoke-VersionedMarkComplete: marking $SrcVersion
    # complete makes IT a valid tier-3 candidate too: if
    # both the marker and last-known-good are invalid at this exact moment,
    # a resolve AFTER mark-complete could have the newest-slot scan pick the
    # brand-new $SrcVersion itself (its own version number sorts newest)
    # instead of the actually-previously-pinned older slot, leaving that real
    # $prev undetected and unprotected.
    $prev = $null
    try {
        $savedRtRoot = $env:AGENT_RT_ROOT
        $savedRtFollow = $env:AGENT_RT_FOLLOW
        $env:AGENT_RT_ROOT = $InstallDir
        # Probe this root's own slot, never a migrated footprint it follows.
        $env:AGENT_RT_FOLLOW = '0'
        $resolverSrc = Join-Path $ScriptDir 'resolve-runtime.ps1'
        if (Test-Path -LiteralPath $resolverSrc) {
            . $resolverSrc
            if ($AwPy) {
                # $AwPy = .../versions/<ver>/{Scripts/python.exe,bin/python};
                # the version is two directory levels up from the interpreter.
                $prev = Split-Path -Leaf (Split-Path -Parent (Split-Path -Parent $AwPy))
            }
        }
    } catch {
        Write-ServiceWarn "Could not resolve pre-activation runtime slot: $($_.Exception.Message)"
    } finally {
        $env:AGENT_RT_ROOT = $savedRtRoot
        $env:AGENT_RT_FOLLOW = $savedRtFollow
    }
    if (-not (Invoke-VersionedMarkComplete)) { return $false }
    # Touch the just-superseded slot's mtime IMMEDIATELY after resolving it,
    # BEFORE activate() runs (see #4451): installs run
    # concurrently by design, so a delay here (activate + status-monitor-
    # restart + last-known-good write all used to run first) leaves a window
    # where a CONCURRENT installer can activate the NEXT generation and run
    # its own gc -- which protects only ITS OWN $prev (the version we are
    # about to activate, not the one before it) -- reaping this $prev before
    # this invocation's own touch/gc ever runs. Touching as early as possible
    # minimizes that exposure window. `gc`'s --min-age-days floor measures a
    # slot's age from its directory mtime (~= install time, versioned_runtime
    # .py's _slot_age_days), NOT from when it stopped being current. Without
    # this touch, a slot installed more than --min-age-days ago (the common
    # case -- most versions live for days between releases) gets ZERO
    # protection from the floor the moment it's superseded. Resetting $prev's
    # mtime here makes the floor measure what it needs to: time-since-
    # superseded, so a plan resolved against it moments before this
    # activation survives the immediately-following gc.
    if ($prev) {
        try {
            $prevSlot = Join-Path (Join-Path $InstallDir 'versions') $prev
            if (Test-Path -LiteralPath $prevSlot) {
                (Get-Item -LiteralPath $prevSlot).LastWriteTime = Get-Date
            }
        } catch {
            Write-ServiceWarn "Could not touch superseded slot mtime ($prevSlot): $($_.Exception.Message)"
        }
    }
    $monitorWasLive = $false
    if (-not $ContextualInstall) {
        $prevHealthPP = $env:PYTHONPATH
        $env:PYTHONPATH = $null
        & $VenvPython -c 'from agent_worktrees.status_monitor_cutover import monitor_live_now as _f; raise SystemExit(0 if _f() else 1)' > $null 2>&1
        $monitorWasLive = ($LASTEXITCODE -eq 0)
        $env:PYTHONPATH = $prevHealthPP
    }
    Assert-SourceRuntime
    # Commit selectors only after publication; failure never rolls back a peer.
    if ($Publish -eq 'wrappers') {
        if (-not (Deploy-Wrappers)) { return $false }
    } elseif ($Publish -eq 'resolvers') {
        if (-not (Deploy-RuntimeResolvers)) { return $false }
    }
    if ($SourceRuntimeIdentity) { $script:SourceRuntimeManifest = New-V3Manifest }
    Assert-SourceRuntime
    & $py $vr --root $InstallDir --link-name '.venv' activate $SrcVersion --no-link 2>&1 |
        ForEach-Object { Write-ServiceChanged $_ }
    if ($LASTEXITCODE -ne 0) {
        Write-ServiceErr "Failed to activate runtime version (marker -> versions/$SrcVersion)"
        return $false
    }
    Write-ServiceOk "Runtime version $SrcVersion active (marker -> versions/$SrcVersion)"
    # Graceful status-monitor cutover: now that the new slot is active, ask the
    # newly-activated runtime to cut over a live resident monitor in-process
    # (or, for a pre-cutover daemon with no routed control endpoint yet, fall
    # back once to the legacy restart path). Incomplete transitions fail the update.
    if (-not $ContextualInstall) {
        try {
            $prevHelperPP = $env:PYTHONPATH
            $env:PYTHONPATH = $null
            $env:AGENT_WORKTREES_MONITOR_WAS_LIVE = if ($monitorWasLive) { '1' } else { '0' }
            & $LinkPython -c 'from agent_worktrees.status_monitor_cutover import installer_after_update as _f; raise SystemExit(_f())' 2>&1 |
                ForEach-Object { Write-ServiceChanged "monitor: $_" }
            if ($LASTEXITCODE -ne 0) {
                Write-ServiceErr "Status-monitor transition incomplete; runtime slot retained"
                return $false
            }
        } catch {
            Write-ServiceErr "Status-monitor transition failed: $($_.Exception.Message)"
            return $false
        }
        finally {
            $env:PYTHONPATH = $prevHelperPP
            Remove-Item Env:AGENT_WORKTREES_MONITOR_WAS_LIVE -ErrorAction SilentlyContinue
        }
    }
    # #742: record the just-activated version as `last-known-good` so a future
    # marker-absent resolution (resolve-runtime.ps1 tier 2) prefers it over a
    # newest-slot guess. Atomic (temp + rename); best-effort, never fatal.
    try {
        $lkgTmp = Join-Path $InstallDir ("last-known-good.tmp." + $PID)
        [IO.File]::WriteAllText($lkgTmp, "$SrcVersion`n")
        Move-Item -LiteralPath $lkgTmp -Destination (Join-Path $InstallDir 'last-known-good') -Force
    } catch {
        try { Remove-Item -LiteralPath $lkgTmp -Force -ErrorAction SilentlyContinue } catch {}
    }
    $prevEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    # --min-age-days is a recency floor protecting a STORED (not-running)
    # path-pinned reference -- launch-session.ps1/.sh's `resolve` bakes the
    # runtime interpreter's path into a plan BEFORE this activation runs; if
    # that plan hasn't launched its pane yet, its baked path names a slot that
    # is neither `current` nor `--keep`-protected nor attributable to a live
    # process (the resolving process already exited). 0.05 days (~72min)
    # matches agent-mcp's init.ps1 precedent for the same class of not-yet-live
    # reference. See #4432 for the concrete failure this closes.
    $gcArgs = @($vr, '--root', $InstallDir, '--link-name', '.venv', 'gc', '--protect-pids', '--min-age-days', '0.05')
    if ($prev) { $gcArgs += @('--keep', $prev) }
    & $LinkPython @gcArgs 2>&1 | ForEach-Object { Write-ServiceChanged "gc: $_" }
    $ErrorActionPreference = $prevEAP
    return $true
}

function Invoke-VersionedActivate {
    param([ValidateSet('none', 'resolvers', 'wrappers')][string]$Publish = 'none')
    <# Thin wrapper: releases the exclusive build lease (if one is held --
       harmless no-op otherwise, e.g. when Test-SlotAlreadyComplete skipped
       the build entirely) regardless of how Invoke-VersionedActivateInner
       returns, so a lease acquired in Deploy-Venv is held through package
       deployment and completion-marker publication and ALWAYS released
       afterward -- never leaked past this run (#5439). #>
    try {
        Invoke-VersionedActivateInner -Publish $Publish
    } finally {
        Exit-VersionedSlotLease
    }
}
# === end install-contract:v3 versioned-venv ===

# Layered project config deliberately omits machine paths. During marketplace
# update the cwd is the installed payload, so resolve the adopted repo's anchor
# from the canonical global repo registry through the previous-good runtime.
if ($HasProject -and -not $RepoDir -and (Test-Path $LinkPython)) {
    try {
        $candidate = & $LinkPython -c "import sys; from agent_worktrees.repos import find_repo; e=find_repo(sys.argv[1]); print((e.local_path('windows') if e else '') or '')" $ProjectName 2>$null
        $candidate = ("$candidate").Trim()
        if ($candidate -and (Test-Path $candidate)) {
            $RepoDir = $candidate
        }
    } catch { }
}

# -- Projects registry ----------------------------------------------------

$ProjectsYamlPath = Join-Path $InstallDir 'projects.yaml'

function Read-ProjectsRegistry {
    <# Read projects.yaml and return hashtable. Returns empty projects hash if file missing. #>
    if (-not (Test-Path $ProjectsYamlPath)) {
        return @{ projects = @{} }
    }
    if (-not (Test-Path $VenvPython)) {
        # Can't parse YAML without Python -- return empty
        return @{ projects = @{} }
    }
    try {
        $raw = & $VenvPython -c "import yaml, json, sys; data = yaml.safe_load(open(sys.argv[1], encoding='utf-8')); print(json.dumps(data))" $ProjectsYamlPath 2>$null
        $parsed = $raw | ConvertFrom-Json
        if (-not $parsed.projects) { $parsed | Add-Member -NotePropertyName 'projects' -NotePropertyValue @{} -Force }
        return $parsed
    } catch {
        return @{ projects = @{} }
    }
}

function Format-YamlValue {
    <# Format a scalar value for YAML output. #>
    param([object]$Val)
    if ($null -eq $Val) { return 'null' }
    if ($Val -is [bool]) { if ($Val) { return 'true' } else { return 'false' } }
    if ($Val -is [string]) { return "`"$($Val -replace '\\', '\\')`"" }
    return "$Val"
}

function Write-YamlFields {
    <# Write fields of a dict/PSCustomObject at a given indent depth. #>
    param([object]$Entry, [int]$Indent = 4)
    $pad = ' ' * $Indent
    $fields = if ($Entry -is [hashtable]) {
        $Entry.GetEnumerator() | Sort-Object Name | ForEach-Object { [PSCustomObject]@{ Name = $_.Key; Value = $_.Value } }
    } elseif ($Entry -is [PSCustomObject]) {
        $Entry.PSObject.Properties
    } else { @() }

    $result = @()
    foreach ($field in $fields) {
        $val = $field.Value
        # Check scalars first: Join-Path and other cmdlets wrap strings in
        # PSObject, making them pass -is [PSCustomObject].  Checking string/
        # ValueType/null before the PSCustomObject test prevents that.
        if ($null -eq $val -or $val -is [string] -or $val -is [ValueType]) {
            $result += "${pad}$($field.Name): $(Format-YamlValue $val)"
        } elseif ($val -is [hashtable] -or $val -is [PSCustomObject]) {
            $result += "${pad}$($field.Name):"
            $result += Write-YamlFields -Entry $val -Indent ($Indent + 2)
        } else {
            $result += "${pad}$($field.Name): $(Format-YamlValue $val)"
        }
    }
    return $result
}

function Register-ProjectEntry {
    <# Thin wrapper: the projects.yaml write lives in ONE place -- the Python
       `register-project-entry` subcommand (installer.register_project). Both
       platform installers call it rather than reimplementing the registry
       logic, so the lean-entry rules, field preservation, and schema stamping
       have a single owner (the drift that caused the anchor bug is removed).
       `expose_agent` is resolved from repos.yaml inside the subcommand. #>
    param([string[]]$ExtraArgs = @())
    if (-not (Test-Path $VenvPython)) { return }
    $awArgs = @('-m', 'agent_worktrees', 'register-project-entry',
                $ProjectName) + $ExtraArgs
    if ($RepoDir -and -not ($ExtraArgs -contains '--repo-dir')) {
        $awArgs += @('--repo-dir', $RepoDir)
    }
    $prevPythonPath = $env:PYTHONPATH
    $savedPayloadRoot = $env:AGENT_WORKTREES_PAYLOAD_ROOT
    try {
        $env:PYTHONPATH = $null
        $env:AGENT_WORKTREES_PAYLOAD_ROOT = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
            $env:COPILOT_PLUGIN_STAGED_FROM
        } else {
            $PluginDir
        }
        & $VenvPython @awArgs
        if ($LASTEXITCODE -ne 0) {
            throw "Project registration failed (exit $LASTEXITCODE)"
        }
    } finally {
        $env:PYTHONPATH = $prevPythonPath
        if ($null -eq $savedPayloadRoot) {
            Remove-Item Env:AGENT_WORKTREES_PAYLOAD_ROOT -ErrorAction SilentlyContinue
        } else {
            $env:AGENT_WORKTREES_PAYLOAD_ROOT = $savedPayloadRoot
        }
    }
}

# -- WSL availability (cached, with timeout) ------------------------------

$script:WslTimeoutSeconds = 5
$script:WslChecked = $false
$script:WslAvailable = $false

function Invoke-WslWithTimeout {
    <# Run wsl.exe with a timeout. Returns @{ Success; ExitCode; Output; TimedOut }. #>
    param(
        [string[]]$Arguments,
        [int]$TimeoutSeconds = $script:WslTimeoutSeconds
    )
    $result = @{ Success = $false; ExitCode = -1; Output = ''; TimedOut = $false }
    try {
        $job = Start-Job -ScriptBlock {
            param($args_)
            $out = & wsl.exe @args_ 2>&1
            [PSCustomObject]@{ ExitCode = $LASTEXITCODE; Output = ($out | Out-String) }
        } -ArgumentList (,@($Arguments))
        $done = Wait-Job $job -Timeout $TimeoutSeconds
        if ($done) {
            $data = Receive-Job $job
            $result.ExitCode = $data.ExitCode
            $result.Output = $data.Output
            $result.Success = ($data.ExitCode -eq 0)
        } else {
            $result.TimedOut = $true
            Stop-Job $job -ErrorAction SilentlyContinue
        }
        Remove-Job $job -Force -ErrorAction SilentlyContinue
    } catch {
        # wsl.exe not found or other fatal error
    }
    return $result
}

function Test-WslAvailable {
    <# One-time check whether WSL is functional. Caches result for this script run. #>
    if ($script:WslChecked) { return $script:WslAvailable }
    $script:WslChecked = $true
    $r = Invoke-WslWithTimeout -Arguments @('-l', '-q')
    if ($r.TimedOut) {
        Write-ServiceWarn "WSL timed out after ${script:WslTimeoutSeconds}s - skipping all WSL operations"
        $script:WslAvailable = $false
        return $false
    }
    if (-not $r.Success) {
        Write-ServiceWarn "WSL not available (exit code $($r.ExitCode)) - skipping all WSL operations"
        $script:WslAvailable = $false
        return $false
    }
    # Verify at least one distro is listed
    $distros = ($r.Output -replace "`0", '') -split "`n" | Where-Object { $_ -match '\S' }
    if ($distros.Count -eq 0) {
        Write-ServiceWarn "No WSL distros found - skipping all WSL operations"
        $script:WslAvailable = $false
        return $false
    }
    $script:WslAvailable = $true
    return $true
}

# -- Machine detection ----------------------------------------------------

$HostnameMap = @{
    # Add entries here if COMPUTERNAME differs from desired machine name.
    # If empty, the lowercase hostname is used as-is.
}

function Resolve-Machine {
    $hostname = $env:COMPUTERNAME
    if ($HostnameMap.ContainsKey($hostname)) {
        return $HostnameMap[$hostname]
    }
    # Parity with the Python `detect_machine` (dotfiles#572): consult
    # machines.yaml (keys, the explicit `hostname` field, and aliases) so a box
    # whose COMPUTERNAME differs from its roster key still resolves to the
    # canonical machine name instead of the raw hostname. Best-effort -- needs
    # the venv and a repo dir with a machines.yaml; otherwise falls through to
    # the lowercase-hostname default below.
    if ($RepoDir -and $VenvPython -and (Test-Path $VenvPython)) {
        try {
            $detected = & $VenvPython -c "import sys; from agent_worktrees.config import detect_machine; print(detect_machine(sys.argv[1]))" $RepoDir 2>$null
            if ($LASTEXITCODE -eq 0 -and $detected) {
                $detected = "$detected".Trim()
                if ($detected) { return $detected }
            }
        } catch { }
    }
    # Unknown machine -- use lowercase hostname as machine name
    return $hostname.ToLower()
}

# -- Helpers --------------------------------------------------------------

function Test-ScriptSyntax {
    <# Validate PowerShell script syntax. Returns $true if valid. #>
    param([string]$Path)
    $tokens = $null; $errors = $null
    [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors) | Out-Null
    if ($errors.Count -gt 0) {
        Write-ServiceErr "Syntax errors in $(Split-Path $Path -Leaf):"
        $errors | ForEach-Object { Write-Host "    $_" -ForegroundColor Red }
        return $false
    }
    return $true
}

function Invoke-NativeCapture {
    <# Windows PowerShell 5.1 promotes native stderr to NativeCommandError.
       Scope ErrorActionPreference to Continue so callers can inspect the real
       exit code and output, then restore the installer's fail-fast behavior. #>
    param([Parameter(Mandatory)][scriptblock]$Command)

    $previousErrorAction = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = (& $Command 2>&1 | Out-String -Width 4096).Trim()
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousErrorAction
    }
    return [pscustomobject]@{ ExitCode = $exitCode; Output = $output }
}

# === install-contract:v3 source-kind -- keep byte-identical across plugins ===
# A runtime footprint's source is inferred from where the installer runs.
# Vendored under the Copilot CLI installed-plugins dir => marketplace;
# anything else (a git checkout) => local.
# === install-contract:v4 marker/toss helpers (#935) ===
function Get-ApplicationPath {
    <# Resolve exactly one application path. Get-Command is array-valued when
       PATH exposes several matches; never let .Source array expansion become a
       newline-joined native command. #>
    param([Parameter(Mandatory)][string[]]$Name)
    foreach ($candidate in $Name) {
        $commands = @(Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue)
        foreach ($command in $commands) {
            $source = [string]$command.Source
            if (-not $source -or $source -match 'WindowsApps') { continue }
            $wingetTarget = Resolve-WinGetPackageExecutable -Source $source
            if ($wingetTarget) { return $wingetTarget }
            if (Test-Path -LiteralPath $source -PathType Leaf) { return $source }
        }
    }
    return $null
}

function Resolve-WinGetPackageExecutable {
    <# WinGet's Links directory can contain a reparse shim that PowerShell
       cannot invoke while native output is redirected. Resolve that link to
       the ordinary package binary before capture. #>
    param([Parameter(Mandatory)][string]$Source)
    if (-not $env:LOCALAPPDATA) { return $null }
    $linksRoot = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'
    $sourceParent = Split-Path -Parent $Source
    if (-not $sourceParent -or -not [string]::Equals(
        [IO.Path]::GetFullPath($sourceParent).TrimEnd('\'),
        [IO.Path]::GetFullPath($linksRoot).TrimEnd('\'),
        [StringComparison]::OrdinalIgnoreCase
    )) {
        return $null
    }
    $link = Get-Item -LiteralPath $Source -Force -ErrorAction SilentlyContinue
    if (-not $link -or
        -not ($link.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        return $null
    }
    $packagesRoot = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
    if (-not (Test-Path -LiteralPath $packagesRoot -PathType Container)) {
        return $null
    }
    $leaf = Split-Path -Leaf $Source
    $enumeration = @{
        LiteralPath = $packagesRoot
        Recurse = $true
        File = $true
        ErrorAction = 'SilentlyContinue'
    }
    if (-not [Management.Automation.WildcardPattern]::ContainsWildcardCharacters(
        $leaf
    )) {
        $enumeration.Filter = $leaf
    }
    $matches = @(Get-ChildItem @enumeration |
        Where-Object {
            [string]::Equals(
                $_.Name,
                $leaf,
                [StringComparison]::OrdinalIgnoreCase
            ) -and $_.Length -gt 0 -and
            -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
        } |
        Select-Object -First 2)
    if ($matches.Count -eq 1) { return [string]$matches[0].FullName }
    return $null
}

function Get-CurrentPowerShellPath {
    <# Return the on-disk host needed to invoke an ExternalScript from the
       Python activation-preservation subprocess. #>
    $processPath = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    if ($processPath -and (Test-Path -LiteralPath $processPath -PathType Leaf)) {
        return $processPath
    }
    $fallback = Get-ApplicationPath -Name @('pwsh', 'powershell')
    if ($fallback) { return $fallback }
    throw "Cannot resolve the current PowerShell host to an executable path"
}

function Resolve-CopilotCommand {
    <# Resolve `copilot` to an argv prefix that Python can execute. Applications
       bypass shadowing aliases/functions; aliases to a differently named
       Application or ExternalScript are followed. Functions and cmdlets are
       intentionally unsupported because they cannot cross the process boundary. #>
    $pending = New-Object System.Collections.Queue
    $pending.Enqueue('copilot')
    $seen = @{}
    $unsupported = New-Object System.Collections.Generic.HashSet[string]

    while ($pending.Count -gt 0) {
        $candidate = [string]$pending.Dequeue()
        if ($seen.ContainsKey($candidate)) { continue }
        $seen[$candidate] = $true

        $application = Get-ApplicationPath -Name @($candidate)
        if ($application) {
            return @($application)
        }

        $commands = @(Get-Command $candidate -All -ErrorAction SilentlyContinue)
        foreach ($command in $commands) {
            $commandType = [string]$command.CommandType
            if ($commandType -eq 'Alias') {
                $unsupported.Add($commandType) | Out-Null
                $target = [string]$command.Definition
                if ($target) { $pending.Enqueue($target) }
                continue
            }
            if ($commandType -eq 'ExternalScript') {
                $scriptPath = [string]$command.Source
                if (-not $scriptPath) { $scriptPath = [string]$command.Path }
                if (
                    $scriptPath -and
                    [IO.Path]::GetExtension($scriptPath) -ieq '.ps1' -and
                    (Test-Path -LiteralPath $scriptPath -PathType Leaf)
                ) {
                    return @(
                        (Get-CurrentPowerShellPath),
                        '-NoProfile',
                        '-File',
                        $scriptPath
                    )
                }
            }
            if ($commandType) { $unsupported.Add($commandType) | Out-Null }
        }
    }

    if ($unsupported.Count -gt 0) {
        $types = (@($unsupported) | Sort-Object) -join ', '
        throw "Copilot CLI resolves only to unsupported PowerShell command type(s): $types"
    }
    return @()
}

function Get-BootstrapPython {
    <# A python to run the stdlib-only versioned_runtime.py helper (#935).
       An explicit prepared interpreter excludes discovery fallbacks.
       Otherwise prefers the freshly-built slot venv python ($VenvDir, present at
       mark-complete before the link is swapped), then the active link's
       python, then a real base python via the `py` launcher -- avoiding the
       Windows Store 'python' alias stub. Returns $null if none.

       -ExcludeVenvDir skips $VenvDir entirely: used when the helper is
       about to INSPECT $VenvDir itself (e.g. the slot-clean liveness
       census) -- using that slot's own interpreter to run the census would
       make the helper process itself show up as "a live process running
       from this slot", permanently self-reporting an incomplete slot with
       a stale python.exe as still in use on every retry. $LinkDir is NOT
       guaranteed to be a different directory from $VenvDir (e.g. legacy
       mode, or a retry where the active link already points at the slot
       under inspection) -- in the current versioned-runtime wiring they
       are in fact always the same path -- so -ExcludeVenvDir must actively
       filter out any candidate that resolves to $VenvDir rather than
       assuming $LinkDir alone is a safe stand-in. This exclusion must also
       cover the `py -3` launcher and `Get-ApplicationPath` PATH-search
       fallbacks below, not just the initial $dirs candidates: if an
       activated target venv has put its own `Scripts` directory on PATH,
       either fallback could still resolve straight back into $VenvDir and
       defeat the whole exclusion. #>
    param([switch]$ExcludeVenvDir, [switch]$ExcludeRuntimeRoot)
    $prepared = Get-Variable -Name BootstrapPython -ValueOnly -ErrorAction SilentlyContinue
    if ($prepared) {
        if (-not [IO.Path]::IsPathRooted($prepared) -or
            [IO.Path]::GetPathRoot($prepared) -match '^(?:[/\\]|[A-Za-z]:)$' -or
            -not [IO.File]::Exists($prepared)) {
            throw 'The prepared bootstrap Python must be an existing absolute executable.'
        }
        $excludedRoot = if ($ExcludeRuntimeRoot) { $InstallDir } elseif ($ExcludeVenvDir) { $VenvDir } else { '' }
        $probe = @'
import json,sys
from pathlib import Path
assert sys.version_info >= (3, 11), 'Prepared bootstrap Python requires 3.11+'
if sys.argv[2]:
    boundary = Path(sys.argv[2]).resolve()
    for value in (sys.argv[1], sys.executable, sys.prefix, sys.base_prefix,
                  getattr(sys, '_base_executable', sys.executable)):
        assert not Path(value).resolve().is_relative_to(boundary), 'Prepared bootstrap Python is inside the excluded runtime'
print(json.dumps(str(Path(sys.executable).resolve())))
'@
        $probeError = ''
        $selected = Invoke-Hidden -FilePath $prepared -ArgList @(
            '-I', '-S', '-B', '-X', 'utf8', '-c', $probe, $prepared, [string]$excludedRoot
        ) -ErrorOutput ([ref]$probeError)
        if ($LASTEXITCODE -ne 0) {
            throw "Prepared bootstrap Python failed qualification (exit ${LASTEXITCODE}): $selected$probeError"
        }
        $resolved = $selected | ConvertFrom-Json -ErrorAction Stop
        if ($resolved -isnot [string] -or -not [IO.Path]::IsPathRooted($resolved) -or
            -not [IO.File]::Exists($resolved)) {
            throw 'Prepared bootstrap Python returned an invalid executable.'
        }
        return $resolved
    }
    $dirs = if ($ExcludeRuntimeRoot) { @() } elseif ($ExcludeVenvDir) { @($LinkDir) } else { @($VenvDir, $LinkDir) }
    foreach ($d in $dirs) {
        if (-not $d) { continue }
        if ($ExcludeVenvDir -and $VenvDir -and ($d -eq $VenvDir)) { continue }
        $p = Join-Path $d 'Scripts\python.exe'
        if (Test-Path $p) { return $p }
    }
    $venvFull = $null
    if ($ExcludeVenvDir -and $VenvDir) {
        $venvFull = [System.IO.Path]::GetFullPath($VenvDir).TrimEnd('\')
    }
    if ($ExcludeRuntimeRoot) {
        $venvFull = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
    }
    $isExcluded = {
        param($candidate)
        if (-not $venvFull -or -not $candidate) { return $false }
        $candidateFull = [System.IO.Path]::GetFullPath($candidate)
        $prefix = "$venvFull$([System.IO.Path]::DirectorySeparatorChar)"
        return $candidateFull.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
    }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $launcher = (Get-Command py -CommandType Application -ErrorAction Stop |
            Select-Object -First 1).Source
        $output = Invoke-Hidden -FilePath $launcher -ArgList @('-3', '-c', 'import sys; print(sys.executable)')
        if ($LASTEXITCODE -eq 0 -and $output -and (Test-Path $output.Trim()) -and -not (& $isExcluded $output.Trim())) {
            return $output.Trim()
        }
    }
    $fallback = Get-ApplicationPath -Name @('python3', 'python')
    if (& $isExcluded $fallback) { return $null }
    return $fallback
}

function Get-PayloadHash {
    <# Payload fingerprint for the completion marker (#935, hardened #2609,
       #5472): sha256 of pyproject.toml + the vendored-lib manifests + every
       actual source file under src/ (this plugin's own package), libs/*/src/
       (its PROMOTED/materialized path-dependencies), and -- #5472 -- every
       [tool.uv.sources] `path = "../../libs/<lib>"` DEV-CHECKOUT dependency's
       own complete directory, which otherwise lives entirely outside
       $PluginDir and is invisible to the libs/ scan. #2609: hashing only the
       manifests missed any content change that didn't also bump the version
       string or touch a dependency list -- exactly a plugin bug fix landing
       in .py source with no pyproject.toml edit -- so `update`/`update
       --force` reported "already at latest" and left the venv silently
       stale even though the marketplace payload had genuinely changed.
       #5472 found the same narrower-scope gap on another adopter for its
       OWN dev-checkout path dependencies specifically. Deterministic
       (sorted relative paths) and content-based (not size/mtime, which a
       checkout/clone can rewrite without changing bytes). Never throws -> ''
       on error, which Test-SlotAlreadyComplete already treats as "unknown,
       force a rebuild" -- so a hashing failure fails toward correctness. #>
    if ($SourceRuntimeIdentity) {
        Assert-SourceRuntime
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
        $sourceRoots = @(Join-Path $PluginDir 'src')
        if (Test-Path $libs) {
            Get-ChildItem $libs -Directory -ErrorAction SilentlyContinue | ForEach-Object {
                $candidate = Join-Path $_.FullName 'src'
                if (Test-Path $candidate) { $sourceRoots += $candidate }
            }
        }
        # #5472: resolve [tool.uv.sources] `path = "..."` entries and
        # fingerprint each one's COMPLETE directory too -- a LOCAL entry
        # (e.g. "libs/<lib>") resolves back under $libs and is already
        # covered above; an EXTERNAL dev-checkout entry (e.g.
        # "../../libs/<lib>") resolves outside $PluginDir entirely and
        # would otherwise never be fingerprinted at all.
        $libsReal = if (Test-Path $libs) { (Resolve-Path $libs).Path } else { $null }
        if (Test-Path $pp) {
            $ppText = Get-Content $pp -Raw
            $sourcesMatch = [regex]::Match($ppText, '(?ms)^\[tool\.uv\.sources\](.*?)(?=^\[|\z)')
            if ($sourcesMatch.Success) {
                $pathMatches = [regex]::Matches($sourcesMatch.Groups[1].Value, 'path\s*=\s*"([^"]*)"')
                foreach ($m in ($pathMatches | Sort-Object { $_.Groups[1].Value })) {
                    $resolvedPath = Join-Path $PluginDir $m.Groups[1].Value
                    if (-not (Test-Path $resolvedPath)) { continue }
                    $resolved = (Resolve-Path $resolvedPath).Path
                    if ($libsReal -and $resolved.StartsWith($libsReal, [StringComparison]::OrdinalIgnoreCase)) { continue }
                    $extPp = Join-Path $resolved 'pyproject.toml'
                    if (Test-Path $extPp) { $parts += (Get-Content $extPp -Raw) }
                    $extSrc = Join-Path $resolved 'src'
                    if (Test-Path $extSrc) { $sourceRoots += $extSrc }
                }
            }
        }
        foreach ($root in $sourceRoots) {
            if (-not (Test-Path $root)) { continue }
            $rootReal = (Resolve-Path $root).Path
            Get-ChildItem $root -Recurse -File -ErrorAction SilentlyContinue |
                Where-Object {
                    $sourceRelative = $_.FullName.Substring($rootReal.Length)
                    $_.Extension -notin @('.pyc', '.pyo') -and
                        $_.Name -ne '__pycache__' -and
                        $sourceRelative -notmatch '(^|[\\/])[^\\/]+\.(egg|dist)-info([\\/]|$)'
                } |
                Sort-Object FullName | ForEach-Object {
                    if ($_.FullName.StartsWith($PluginDir.ToString(), [StringComparison]::OrdinalIgnoreCase)) {
                        $rel = $_.FullName.Substring($PluginDir.ToString().Length).Replace('\', '/')
                    } else {
                        # An external dev-checkout root (outside $PluginDir)
                        # has no meaningful $PluginDir-relative path -- key
                        # it relative to its own resolved root instead so
                        # the recorded identity stays deterministic.
                        $rel = $_.FullName.Substring($rootReal.Length).Replace('\', '/')
                    }
                    $parts += $rel
                    $parts += (Get-Content $_.FullName -Raw -ErrorAction SilentlyContinue)
                }
        }
        $joined = [string]::Join("`n", $parts)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        $bytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($joined))
        return (-join ($bytes | ForEach-Object { $_.ToString('x2') }))
    } catch { return '' }
}

function Get-VersionedSlotLeasePath {
    Join-Path $InstallDir ".build-lease-$SrcVersion.lock"
}

$script:VersionedSlotLeaseHandle = $null

function Enter-VersionedSlotLease {
    <# Acquire an OS-level exclusive lock for building THIS version's slot,
       held for the remainder of this process's lifetime (released explicitly
       by Exit-VersionedSlotLease, or automatically by the OS the instant this
       process exits/crashes -- there is never a stale lease to detect or
       reclaim, unlike a PID-recorded marker file). A slot-clean liveness
       check alone is check-then-act: two concurrent installer invocations
       could both observe a clean slot (neither has started its external
       build yet) and then both build into it -- this lease is what actually
       serializes them (#5439). Returns $true if acquired (or a no-op in
       legacy mode); $false if another live process already holds it, OR the
       lease file itself couldn't be opened for some OTHER reason (a
       permission/path/storage failure) -- callers must treat both exactly
       like a dirty slot and refuse to build, but should tell those two
       causes apart in their own message: `$script:VersionedSlotLeaseFailureReason`
       is 'contention' for a genuine sharing violation (ERROR_SHARING_VIOLATION
       /ERROR_LOCK_VIOLATION on Windows, EAGAIN/EWOULDBLOCK on Unix), or the
       raw exception message for anything else --
       catching bare `[System.IO.IOException]` would otherwise misreport every
       cause (disk full, permission denied, path too long, ...) as "another
       process is building this slot", sending an operator chasing a retry
       loop instead of the real, persistent failure. Idempotent: a second call
       while already held is a no-op. #>
    $script:VersionedSlotLeaseFailureReason = $null
    if (-not $VersionedRuntime) { return $true }
    if ($script:VersionedSlotLeaseHandle) { return $true }
    $leasePath = Get-VersionedSlotLeasePath
    try {
        $script:VersionedSlotLeaseHandle = [System.IO.File]::Open(
            $leasePath, [System.IO.FileMode]::OpenOrCreate,
            [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
        return $true
    } catch [System.IO.IOException] {
        $ERROR_SHARING_VIOLATION = 32
        $ERROR_LOCK_VIOLATION = 33
        $ioException = $_.Exception
        while ($ioException -isnot [System.IO.IOException] -and $ioException.InnerException) {
            $ioException = $ioException.InnerException
        }
        $nativeCode = $ioException.HResult -band 0xFFFF
        $posixWouldBlock = $false
        if ($env:OS -ne 'Windows_NT') {
            $posixWouldBlock = (
                ([System.Runtime.InteropServices.RuntimeInformation]::IsOSPlatform([System.Runtime.InteropServices.OSPlatform]::Linux) -and $nativeCode -eq 11) -or
                ([System.Runtime.InteropServices.RuntimeInformation]::IsOSPlatform([System.Runtime.InteropServices.OSPlatform]::OSX) -and $nativeCode -eq 35)
            )
        }
        $windowsContention = $env:OS -eq 'Windows_NT' -and ($nativeCode -eq $ERROR_SHARING_VIOLATION -or $nativeCode -eq $ERROR_LOCK_VIOLATION)
        if ($windowsContention -or $posixWouldBlock) {
            $script:VersionedSlotLeaseFailureReason = 'contention'
        } else {
            $script:VersionedSlotLeaseFailureReason = $_.Exception.Message
        }
        return $false
    } catch {
        # `File.Open` reports other persistent failures -- an ACL denial,
        # for one -- as `UnauthorizedAccessException` or another exception
        # type entirely, NOT `IOException`. Catching only IOException let
        # those bypass this function's own error-reason bookkeeping and
        # throw out of it uncaught instead of returning $false with a
        # real reason the caller can report.
        $script:VersionedSlotLeaseFailureReason = $_.Exception.Message
        return $false
    }
}

function Exit-VersionedSlotLease {
    <# Release a lease acquired by Enter-VersionedSlotLease, if any is held.
       Safe to call unconditionally (no-op) when no lease was acquired --
       e.g. Test-SlotAlreadyComplete skipped the build entirely this run. #>
    if ($script:VersionedSlotLeaseHandle) {
        try { $script:VersionedSlotLeaseHandle.Dispose() } catch {}
        $script:VersionedSlotLeaseHandle = $null
    }
}

function Wait-ForVersionedSlotLease {
    <# Bounded join for genuine lease contention (phase-3-runtime-admission,
       #5472/#5788): polls for the lease on a real wall-clock deadline
       (AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC) instead of refusing on the
       first contention observation, so a concurrent first build that
       finishes within the budget is picked up automatically rather than
       requiring an operator (or an unattended resumed launch) to re-run
       manually. The caller's OWN post-acquisition Test-SlotAlreadyComplete
       re-check (already required by #5439) is what lets a finished winner
       be reused here rather than raced. Only genuine contention is
       retried -- any OTHER Enter-VersionedSlotLease failure (permission/
       path/storage) returns immediately, since waiting out a persistent,
       non-transient failure would just convert a fast, actionable error
       into a slow, identical one. Returns $true iff the lease was
       ultimately acquired. #>
    if (Enter-VersionedSlotLease) { return $true }
    if ($script:VersionedSlotLeaseFailureReason -ne 'contention') { return $false }

    $waitSeconds = 180
    $waitRaw = $env:AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC
    if ($waitRaw) {
        $parsedWait = 0
        if ([int]::TryParse([string]$waitRaw, [ref]$parsedWait)) { $waitSeconds = $parsedWait }
    }
    $pollMs = 1000
    $pollRaw = $env:AGENT_WORKTREES_SLOT_LEASE_POLL_MS
    if ($pollRaw) {
        $parsedPoll = 0
        if ([int]::TryParse([string]$pollRaw, [ref]$parsedPoll) -and $parsedPoll -gt 0) {
            $pollMs = $parsedPoll
        }
        # A non-positive or unparseable override is ignored (keeps the
        # 1000ms default) rather than passed through: 0 would busy-spin
        # this loop, and a negative value makes Start-Sleep throw.
    }
    if ($waitSeconds -le 0) { return $false }

    $deadline = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $remainingMs = ($waitSeconds * 1000) - $deadline.Elapsed.TotalMilliseconds
        if ($remainingMs -le 0) { return $false }
        # Cap this poll's sleep to whatever budget remains, so the final
        # iteration can never itself overshoot the configured deadline
        # (a large AGENT_WORKTREES_SLOT_LEASE_POLL_MS must not silently
        # turn a short wait budget into a much longer actual wait).
        $sleepMs = [Math]::Min($pollMs, $remainingMs)
        Start-Sleep -Milliseconds ([Math]::Max(1, [int]$sleepMs))
        if (Enter-VersionedSlotLease) { return $true }
        if ($script:VersionedSlotLeaseFailureReason -ne 'contention') { return $false }
    }
}

function Invoke-VersionedSlotClean {
    Assert-SourceRuntime
    if (-not $VersionedRuntime) { throw 'Construction requires a versioned runtime candidate' }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython -ExcludeVenvDir
    if (-not $py) { throw 'Construction requires a bootstrap Python interpreter' }
    if (-not (Get-Command Start-RuntimeConstruction -ErrorAction SilentlyContinue)) {
        $helpers = (& $py -I $vr --root $InstallDir construction-shell --shell ps1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Canonical construction adapter is unavailable' }
        Invoke-Expression $helpers
    }
    $script:RuntimeConstructionReuse = Start-RuntimeConstruction `
        -Python $py -Helper $vr -Root $InstallDir -Version $SrcVersion `
        -PayloadHash (Get-PayloadHash) -LinkName (Split-Path -Leaf $LinkDir)
    Assert-SourceRuntime
    return $true
}

function Invoke-VersionedMarkComplete {
    param([string]$PayloadHash = '')
    Assert-SourceRuntime
    $actualHash = Get-PayloadHash
    if (-not $actualHash) {
        throw 'Runtime input fingerprint unavailable -- refusing completion publication'
    }
    if ($PayloadHash -and $PayloadHash -ne $actualHash) {
        throw 'Payload changed during construction; completion refused'
    }
    Complete-RuntimeConstruction -PayloadHash $actualHash
    return $true
}

function Test-SlotAlreadyComplete {
    <# "Create forward, never touch an already-activated slot" gate (#2174):
       an already-completed slot whose content hash still matches the current
       payload must be a true no-op -- Deploy-Venv/Deploy-Package must never
       reinstall into it. Without this, `update` unconditionally reinstalled
       into $VenvDir on every invocation, including the CURRENTLY ACTIVE, live
       slot (current-version / last-known-good already point at it, and a
       long-lived process such as the status-monitor daemon or a foreground
       `pr-watch wait` may be running out of it) -- an in-place reinstall then
       collides with Windows file locks on the running interpreter's open
       module files. Returns $true only when the exact target version's slot
       is present, healthy (has a valid completion marker), and its recorded
       payload hash matches the CURRENT source tree -- i.e. nothing to do.
       No-op ($false, forcing the normal build path) in legacy mode or when
       the bootstrap python / versioned_runtime.py helper is unavailable, so a
       missing prerequisite never silently skips a real build. #>
    if (-not $VersionedRuntime) { return $false }
    $vr = Join-Path $PSScriptRoot 'versioned_runtime.py'
    $py = Get-BootstrapPython
    if (-not $py) { return $false }
    $payloadHash = Get-PayloadHash
    if (-not $payloadHash) { return $false }
    $icArgs = @($vr, '--root', $InstallDir, '--link-name', (Split-Path -Leaf $LinkDir),
                'is-complete', $SrcVersion, '--expect-hash', $payloadHash)
    $result = Invoke-NativeCapture { & $py @icArgs }
    return ($result.ExitCode -eq 0)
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

function New-V3Manifest {
    <# Unified schema_version 3 manifest -- self-contained per plugin. Records
       the source footprint (local vs marketplace); written atomically. #>
    Assert-SourceRuntime
    $pluginPath = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
        $env:COPILOT_PLUGIN_STAGED_FROM
    } else {
        $PluginDir.ToString()
    }
    $kind = Get-SourceKind -PluginPath $pluginPath
    $ver = '0.0.0'
    $pyproj = Join-Path $PluginDir 'pyproject.toml'
    if (Test-Path $pyproj) {
        $vl = Select-String -Path $pyproj -Pattern '^\s*version\s*=' | Select-Object -First 1
        if ($vl) { $ver = ($vl.Line -replace '.*=\s*"([^"]+)".*','$1') }
    }
    $commit = $null; $branch = $null; $dirty = $false
    if ($kind -eq 'local') {
        $g = Get-GitInfo -Path (Split-Path -Parent (Split-Path -Parent $pluginPath))
        $commit = $g.commit; $branch = $g.branch; $dirty = $g.dirty
    }
    # Content fingerprint (#2174): a `marketplace` deploy never has a git
    # `commit` to compare against (it isn't a git checkout the launcher's
    # repo_dir can `git log`), so the staleness check falls back to comparing
    # this fingerprint against a fresh one of the current payload dir. Reuse
    # the canonical Python implementation (`update_stage.fingerprint`) via the
    # just-deployed venv rather than reimplementing the hash in PowerShell, so
    # the two sides can never drift apart. Best-effort: a failure here must
    # never fail the deploy -- the staleness check already treats a missing
    # fingerprint as "unknown" and behaves exactly as it did before this field
    # existed.
    $payloadFingerprint = $null
    if (Test-Path $VenvPython) {
        try {
            $normPluginPath = ($pluginPath -replace '\\', '/')
            $pyCode = "from agent_worktrees.update_stage import fingerprint; from pathlib import Path; print(fingerprint(Path(r'$normPluginPath')))"
            $fpResult = Invoke-NativeCapture { & $VenvPython -c $pyCode }
            if ($fpResult.ExitCode -eq 0 -and $fpResult.Output.Trim()) {
                $payloadFingerprint = $fpResult.Output.Trim()
            }
        } catch {}
    }
    $manifestVenv = if ($SourceRuntimeIdentity) { $VenvDir } else { $LinkDir }
    $manifest = [ordered]@{
        schema_version = 3
        service        = 'agent-worktrees'
        deployed_at    = (Get-Date -Format 'o')
        deployed_by    = "$($env:COMPUTERNAME.ToLower())-windows"
        source         = [ordered]@{
            kind                = $kind
            path                = ($pluginPath -replace '\\', '/')
            repo                = 'copilot-extensions'
            plugin              = 'agent-worktrees'
            version             = $ver
            commit              = $commit
            branch              = $branch
            dirty               = $dirty
            payload_fingerprint = $payloadFingerprint
        }
        venv           = ($manifestVenv -replace '\\', '/')
        runtime        = 'python'
    }
    if ($SourceRuntimeIdentity) {
        $fields = $SourceRuntimeIdentity | ConvertFrom-Json
        $manifest.runtime_version = $fields.runtime_version
        $manifest.runtime_source = $fields.runtime_source
    }
    return $manifest
}

function Write-V3Manifest {
    if ((Get-Variable PythonRuntimeManifestPublished -Scope Script -ValueOnly -ErrorAction SilentlyContinue) -eq $true) {
        Write-ServiceOk 'Deploy manifest published by the retained Python lifecycle'
        return
    }
    $manifestPath = Join-Path $InstallDir 'deploy-manifest.json'
    $pluginPath = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
        $env:COPILOT_PLUGIN_STAGED_FROM
    } else { $PluginDir.ToString() }
    if ($SourceRuntimeIdentity) {
        if (-not $script:SourceRuntimeManifest) { throw 'Source manifest was not prepared before activation' }
        $manifest = $script:SourceRuntimeManifest
    } else {
        $manifest = New-V3Manifest
    }
    $kind = $manifest.source.kind
    if ($ContextualInstall) {
        $temporaryManifest = "$manifestPath.tmp-$PID"
        [System.IO.File]::WriteAllText(
            $temporaryManifest, ($manifest | ConvertTo-Json -Depth 8),
            (New-Object System.Text.UTF8Encoding($false))
        )
        Move-Item -LiteralPath $temporaryManifest -Destination $manifestPath -Force
        Write-ServiceOk "Deploy manifest written (source: $kind)"
        return
    }
    if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        throw 'Runtime interpreter required for owned deploy-manifest publication.'
    }
    $bindingHelper = Join-Path $PluginDir 'scripts\command_binding.py'
    $previousOutputEncoding = $OutputEncoding
    try {
        $OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        $manifest | ConvertTo-Json -Depth 8 | & $VenvPython -B -E -X utf8 $bindingHelper `
            --payload-root $PluginDir --plugin-id agent-worktrees --legacy-root $InstallDir `
            --publish-legacy --write-manifest --source-payload-root $pluginPath `
            --project-root $admissionProject | Out-Null
        $bindingExit = $LASTEXITCODE
    } finally {
        $OutputEncoding = $previousOutputEncoding
    }
    if ($bindingExit -ne 0) {
        throw 'Command ownership validation refused deploy-manifest publication.'
    }
    Write-ServiceOk "Deploy manifest written (source: $kind)"
}

function Test-UvConfiguredIndex {
    if ($env:UV_CONFIG_FILE) {
        $configPaths = @($env:UV_CONFIG_FILE)
    } else {
        $configPaths = @()
        if ($env:APPDATA) {
            $configPaths += Join-Path $env:APPDATA 'uv\uv.toml'
        }
        if ($env:PROGRAMDATA) {
            $configPaths += Join-Path $env:PROGRAMDATA 'uv\uv.toml'
        }
    }
    foreach ($configPath in $configPaths) {
        if (-not $configPath -or -not (Test-Path -LiteralPath $configPath)) { continue }
        $inIndex = $false
        foreach ($line in Get-Content -LiteralPath $configPath) {
            $value = ($line -replace '\s+#.*$', '').Trim()
            if ($value -match '^index-url\s*=') { return $true }
            if ($value -match '^\[\[index\]\]$') {
                $inIndex = $true
                continue
            }
            if ($value -match '^\[') { $inIndex = $false }
            if ($inIndex -and $value -match '^default\s*=\s*true$') {
                return $true
            }
        }
    }
    return $false
}

function Ensure-UvIndex {
    <# Bridge the governed pip index-url to uv. uv does not read pip.conf, so a
       governed feed (where public PyPI is blocked) must be exported as
       UV_DEFAULT_INDEX or uv resolves against public PyPI and fails. No-op when
       uv already has an environment or file-configured index, or when pip has no
       configured index. Mirrors install.sh's `_ensure_uv_index`. #>
    if ($env:UV_DEFAULT_INDEX -or $env:UV_INDEX_URL -or (Test-UvConfiguredIndex)) { return }
    $idx = ''
    if (Get-Command pip -CommandType Application -ErrorAction SilentlyContinue) {
        $result = Invoke-NativeCapture { & pip config get global.index-url }
        if ($result.ExitCode -eq 0) { $idx = $result.Output }
    }
    if (-not $idx) {
        $pythonPath = Get-ApplicationPath -Name @('python')
        if (-not $pythonPath) { $pythonPath = Get-BootstrapPython }
        if ($pythonPath) {
            $result = Invoke-NativeCapture { & $pythonPath -m pip config get global.index-url }
            if ($result.ExitCode -eq 0) { $idx = $result.Output }
        }
    }
    if (-not $idx) {
        $configPaths = @($env:PIP_CONFIG_FILE)
        if ($env:APPDATA) {
            $configPaths += Join-Path $env:APPDATA 'pip\pip.ini'
        }
        if ($env:PROGRAMDATA) {
            $configPaths += Join-Path $env:PROGRAMDATA 'pip\pip.ini'
        }
        foreach ($configPath in $configPaths) {
            if (-not $configPath -or -not (Test-Path -LiteralPath $configPath)) { continue }
            $match = Select-String -LiteralPath $configPath `
                -Pattern '^\s*index-url\s*=\s*(\S+)\s*$' |
                Select-Object -First 1
            if ($match) {
                $idx = $match.Matches[0].Groups[1].Value
                break
            }
        }
    }
    if ($idx) {
        $env:UV_DEFAULT_INDEX = $idx
        Write-ServiceChanged "uv index derived from pip config (governed-feed bridge)"
    }
}

function Ensure-Uv {
    $existing = Get-ApplicationPath -Name @('uv')
    if ($existing) {
        $result = Invoke-NativeCapture { & $existing --version }
        if ($result.ExitCode -eq 0) { return $true }
    }

    $toolDir = Join-Path $InstallDir 'tool'
    $uvPath = Join-Path $toolDir 'uv.exe'
    if (Test-Path -LiteralPath $uvPath) {
        $result = Invoke-NativeCapture { & $uvPath --version }
        if ($result.ExitCode -eq 0) {
            $env:PATH = "$toolDir;$env:PATH"
            return $true
        }
        Remove-Item -LiteralPath $uvPath -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath (Join-Path $toolDir 'uvx.exe') `
            -Force -ErrorAction SilentlyContinue
    }

    $pythonPath = Get-ApplicationPath -Name @('python', 'python3')
    if (-not $pythonPath) { $pythonPath = Get-BootstrapPython }
    if (-not $pythonPath) {
        Write-ServiceErr 'uv is absent and no Python is available to bootstrap it'
        return $false
    }

    $arch = if ($env:PROCESSOR_ARCHITEW6432) {
        $env:PROCESSOR_ARCHITEW6432
    } else {
        $env:PROCESSOR_ARCHITECTURE
    }
    if ($arch -eq 'AMD64') {
        $asset = 'uv-x86_64-pc-windows-msvc.zip'
    } elseif ($arch -eq 'ARM64') {
        $asset = 'uv-aarch64-pc-windows-msvc.zip'
    } else {
        Write-ServiceErr "uv bootstrap does not support Windows architecture: $arch"
        return $false
    }

    Write-ServiceChanged "uv not found -- vendoring the official Windows release into $toolDir"
    Ensure-InstallDir $toolDir
    $urlTemplate = $env:AGENT_WORKTREES_UV_BOOTSTRAP_URL
    if (-not $urlTemplate) {
        $urlTemplate = 'https://github.com/astral-sh/uv/releases/latest/download/{asset}'
    }
    $url = $urlTemplate.Replace('{asset}', $asset)
    $bootstrap = @'
import os
import pathlib
import shutil
import sys
import tempfile
import urllib.request
import zipfile

url, target = sys.argv[1:3]
target = pathlib.Path(target)
request = urllib.request.Request(url, headers={'User-Agent': 'agent-worktrees-bootstrap'})
fd, archive = tempfile.mkstemp(suffix='.zip')
os.close(fd)
staging = pathlib.Path(tempfile.mkdtemp(prefix='uv-stage-', dir=target.parent))
try:
    with urllib.request.urlopen(request, timeout=120) as response, open(archive, 'wb') as out:
        shutil.copyfileobj(response, out)
    found = set()
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            name = pathlib.PurePosixPath(member).name
            if name not in {'uv.exe', 'uvx.exe'}:
                continue
            with bundle.open(member) as source, open(staging / name, 'wb') as out:
                shutil.copyfileobj(source, out)
            found.add(name)
    if 'uv.exe' not in found:
        raise RuntimeError('uv.exe was absent from the release archive')
    target.mkdir(parents=True, exist_ok=True)
    if (staging / 'uvx.exe').exists():
        os.replace(staging / 'uvx.exe', target / 'uvx.exe')
    os.replace(staging / 'uv.exe', target / 'uv.exe')
finally:
    try:
        pathlib.Path(archive).unlink()
    except FileNotFoundError:
        pass
    shutil.rmtree(staging, ignore_errors=True)
'@
    $result = Invoke-NativeCapture { & $pythonPath -c $bootstrap $url $toolDir }
    if ($result.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $uvPath)) {
        Write-ServiceErr "Failed to vendor uv: $($result.Output)"
        return $false
    }
    $result = Invoke-NativeCapture { & $uvPath --version }
    if ($result.ExitCode -ne 0) {
        Remove-Item -LiteralPath $uvPath -Force -ErrorAction SilentlyContinue
        Write-ServiceErr "Vendored uv is not executable: $($result.Output)"
        return $false
    }
    $env:PATH = "$toolDir;$env:PATH"
    Write-ServiceOk "Vendored uv into $toolDir"
    return $true
}

function Invoke-VenvPackageInstall {
    param(
        [Parameter(Mandatory)][string]$VenvPython,
        [Parameter(Mandatory)][string]$PkgName,
        [Parameter(Mandatory)][string]$PkgDir
    )
    $uvPath = Get-ApplicationPath -Name @('uv')
    if (-not $uvPath) {
        return [pscustomobject]@{
            ExitCode = 1
            Output = 'uv is required; unrestricted pip fallback is not supported'
        }
    }
    Ensure-UvIndex
    return Invoke-NativeCapture {
        & $VenvPython -I (Join-Path $PSScriptRoot 'installer_dependency_policy.py') `
            --uv $uvPath -- --python $VenvPython `
            --reinstall-package $PkgName "$PkgDir" --quiet
    }
}

function Deploy-Package {
    <# Install the agent_worktrees package into the venv via uv (non-editable),
       then stamp build info into the INSTALLED site-packages copy. Replaces the
       old file-copy-to-lib + PYTHONPATH model. Requires the venv to exist. #>
    Assert-SourceRuntime
    $pyproj = Join-Path $PluginDir 'pyproject.toml'
    if (-not (Test-Path $pyproj)) {
        Write-ServiceErr "Plugin source not found: $PluginDir"
        return $false
    }

    # Purge stale in-tree build artifacts before building. A setuptools build
    # writes build\lib\... (and *.egg-info) into the source tree; on the NEXT
    # deploy an isolated build copies the whole source dir -- including that
    # stale build\lib -- and repackages the OLD code from it instead of the
    # fresh src\ tree (symptom: venv reports the new version yet imports old
    # code). Removing these forces a clean rebuild from src\ on every deploy.
    # Covers the plugin and its vendored libs.
    foreach ($pat in @(
            (Join-Path $PluginDir 'build'),
            (Join-Path $PluginDir 'src\*.egg-info'),
            (Join-Path $PluginDir 'libs\*\build'),
            (Join-Path $PluginDir 'libs\*\src\*.egg-info'))) {
        Get-Item $pat -ErrorAction SilentlyContinue |
            ForEach-Object { Remove-Item $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
    }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'

    # On Windows, the console-script exe (Scripts\agent-worktrees.exe) may be
    # held open by a running invocation -- most commonly the bare launcher/
    # picker process that hosts the current session. uv does remove-then-write,
    # and Windows denies *deleting* an in-use exe (os error 5) even though it
    # *allows renaming* it. So pre-emptively move any locked console script
    # aside; uv then writes a fresh one and the old process keeps its renamed
    # handle until it exits. Best-effort cleanup of prior stashes too.
    $scriptsDir = Join-Path $VenvDir 'Scripts'
    $consoleExe = Join-Path $scriptsDir 'agent-worktrees.exe'
    if (Test-Path $consoleExe) {
        try {
            Remove-Item $consoleExe -Force -ErrorAction Stop
        } catch {
            $stash = "$consoleExe.old-$(Get-Date -Format yyyyMMddHHmmss)"
            try {
                Rename-Item $consoleExe $stash -ErrorAction Stop
            } catch {
                Write-ServiceErr "Console script is locked and could not be moved aside: $consoleExe"
                $ErrorActionPreference = $prevEAP
                return $false
            }
        }
    }
    Get-ChildItem (Join-Path $scriptsDir 'agent-worktrees.exe.old-*') -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue }

    # Vendored config-schema-migration lib (agent-config-migrate / module
    # config_migrate). Install it first so the package dependency resolves from
    # the local path on every deploy. Plugin-vendored (marketplace/release
    # layout) or, when absent, the monorepo's own canonical `libs/config-migrate`
    # (git-checkout/dev layout, where this is a `uv`-editable canonical
    # reference with no per-plugin copy -- vendor-pointer-generalization
    # effort, Phase 1). Needed even when `uv` is available, since the
    # `Invoke-VenvPackageInstall` fallback to bare `python -m pip` (used when
    # `uv` is absent) does not honor `[tool.uv.sources]` at all.
    $cfgMigrateDir = Join-Path $PluginDir 'libs\config-migrate'
    if (-not (Test-Path (Join-Path $cfgMigrateDir 'pyproject.toml'))) {
        $cfgMigrateDir = Join-Path $PluginDir '..\..\libs\config-migrate'
    }
    if (Test-Path (Join-Path $cfgMigrateDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-config-migrate' -PkgDir $cfgMigrateDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "config-migrate library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored plugin-resolution lib (agent-plugin-resolve / module
    # plugin_resolve). Plugin-vendored (marketplace/release layout) or, when
    # absent, the monorepo's own canonical `libs/plugin-resolve` (git-checkout/
    # dev layout, uv-editable canonical reference -- vendor-pointer-
    # generalization effort, Phase 1). Needed even when `uv` is available,
    # since the `Invoke-VenvPackageInstall` fallback to bare `python -m pip`
    # (used when `uv` is absent) does not honor `[tool.uv.sources]` at all.
    $pluginResolveDir = Join-Path $PluginDir 'libs\plugin-resolve'
    if (-not (Test-Path (Join-Path $pluginResolveDir 'pyproject.toml'))) {
        $pluginResolveDir = Join-Path $PluginDir '..\..\libs\plugin-resolve'
    }
    if (Test-Path (Join-Path $pluginResolveDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-plugin-resolve' -PkgDir $pluginResolveDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "plugin-resolve library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored plugin contribution registry lib (agent-dropin-registry /
    # module dropin_registry). Same dev/release-layout fallback as
    # config-migrate/plugin-resolve above (vendor-pointer-generalization
    # effort, Phase 1).
    $dropinRegistryDir = Join-Path $PluginDir 'libs\dropin-registry'
    if (-not (Test-Path (Join-Path $dropinRegistryDir 'pyproject.toml'))) {
        $dropinRegistryDir = Join-Path $PluginDir '..\..\libs\dropin-registry'
    }
    if (Test-Path (Join-Path $dropinRegistryDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-dropin-registry' -PkgDir $dropinRegistryDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "dropin-registry library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored plugin activation/inventory lib (agent-plugin-activation /
    # module plugin_activation). Installed AFTER dropin-registry and
    # plugin-resolve above: it imports both at module load time, so its own
    # install step must come after theirs (mirrors agent-logger's own
    # install-order guard). Same dev/release-layout fallback (vendor-pointer-
    # generalization effort, Phase 1).
    $pluginActivationDir = Join-Path $PluginDir 'libs\plugin-activation'
    if (-not (Test-Path (Join-Path $pluginActivationDir 'pyproject.toml'))) {
        $pluginActivationDir = Join-Path $PluginDir '..\..\libs\plugin-activation'
    }
    if (Test-Path (Join-Path $pluginActivationDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-plugin-activation' -PkgDir $pluginActivationDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "plugin-activation library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored zero-downtime cutover lib (agent-zdd / module zdd). Install it
    # before the main package so the bare `python -m pip` fallback path (used
    # when `uv` is absent and therefore ignoring `[tool.uv.sources]`) never
    # tries to resolve this unpublished dependency from the package index.
    $zddDir = Join-Path $PluginDir 'libs\zdd'
    if (Test-Path (Join-Path $zddDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-zdd' -PkgDir $zddDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "zdd library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored remote-login-shell lib (agent-remote-login-shell / module
    # remote_login_shell, copilot-extensions#5207). Same dev/release-layout
    # fallback as dropin-registry above.
    $remoteLoginShellDir = Join-Path $PluginDir 'libs\remote-login-shell'
    if (-not (Test-Path (Join-Path $remoteLoginShellDir 'pyproject.toml'))) {
        $remoteLoginShellDir = Join-Path $PluginDir '..\..\libs\remote-login-shell'
    }
    if (Test-Path (Join-Path $remoteLoginShellDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-remote-login-shell' -PkgDir $remoteLoginShellDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "remote-login-shell library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored machine-transport lib (agent-machine-transport / module
    # machine_transport). Same dev/release-layout fallback as
    # remote-login-shell above -- installed after it since machine-transport
    # itself depends on remote-login-shell.
    $machineTransportDir = Join-Path $PluginDir 'libs\machine-transport'
    if (-not (Test-Path (Join-Path $machineTransportDir 'pyproject.toml'))) {
        $machineTransportDir = Join-Path $PluginDir '..\..\libs\machine-transport'
    }
    if (Test-Path (Join-Path $machineTransportDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-machine-transport' -PkgDir $machineTransportDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "machine-transport library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored update-telemetry lib (agent-update-telemetry / module
    # update_telemetry). Same dev/release-layout fallback as machine-transport
    # above; stdlib-only, so it has no ordering constraint of its own.
    $updateTelemetryDir = Join-Path $PluginDir 'libs\update-telemetry'
    if (-not (Test-Path (Join-Path $updateTelemetryDir 'pyproject.toml'))) {
        $updateTelemetryDir = Join-Path $PluginDir '..\..\libs\update-telemetry'
    }
    if (Test-Path (Join-Path $updateTelemetryDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-update-telemetry' -PkgDir $updateTelemetryDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "update-telemetry library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Vendored process-telemetry lib (agent-process-telemetry / module
    # process_telemetry). Optional consumer-telemetry command route; inert
    # without its local admission file. Same dev/release-layout fallback.
    $processTelemetryDir = Join-Path $PluginDir 'libs\process-telemetry'
    if (-not (Test-Path (Join-Path $processTelemetryDir 'pyproject.toml'))) {
        $processTelemetryDir = Join-Path $PluginDir '..\..\libs\process-telemetry'
    }
    if (Test-Path (Join-Path $processTelemetryDir 'pyproject.toml')) {
        $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-process-telemetry' -PkgDir $processTelemetryDir
        if ($libRes.ExitCode -ne 0) {
            Write-ServiceErr "process-telemetry library install failed (exit $($libRes.ExitCode))"
            if ($libRes.Output.Trim()) { Write-ServiceErr ("install: " + $libRes.Output.Trim()) }
            $ErrorActionPreference = $prevEAP
            return $false
        }
    }

    # Shared PR filter semantics must resolve locally, never from an index.
    $prFiltersDir = Join-Path $PluginDir 'libs\pr-filters'
    if (-not (Test-Path (Join-Path $prFiltersDir 'pyproject.toml'))) {
        $prFiltersDir = Join-Path $PluginDir '..\..\libs\pr-filters'
    }
    if (-not (Test-Path (Join-Path $prFiltersDir 'pyproject.toml'))) {
        Write-ServiceErr "Required pr-filters library source is unavailable"
        $ErrorActionPreference = $prevEAP
        return $false
    }
    $libRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-pr-filters' -PkgDir $prFiltersDir
    if ($libRes.ExitCode -ne 0) {
        Write-ServiceErr "pr-filters library install failed (exit $($libRes.ExitCode))"
        $ErrorActionPreference = $prevEAP
        return $false
    }

    $installRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgName 'agent-worktrees' -PkgDir $PluginDir
    $rc = $installRes.ExitCode
    $ErrorActionPreference = $prevEAP
    if ($rc -ne 0) {
        Write-ServiceErr "Package install failed (exit $rc)"
        if ($installRes.Output.Trim()) { Write-ServiceErr ("install: " + $installRes.Output.Trim()) }
        return $false
    }

    # Strip the uv-regenerated console-script trampoline(s) (SAC-blocked, unused).
    Remove-ConsoleTrampolines -VenvDir $VenvDir

    # Retire the legacy file-copy package dir FIRST, so a stale ambient
    # PYTHONPATH=...\lib cannot make the import below resolve to the old copy
    # (and so it can't shadow the venv copy at runtime).
    if (Test-Path $LibDir) {
        Remove-Item $LibDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    # Stamp build info into the installed copy so --version reflects this deploy.
    # Clear PYTHONPATH for the resolution so the import resolves to site-packages.
    $prevPP = $env:PYTHONPATH
    $env:PYTHONPATH = ''
    $pkgDir = (& $VenvPython -c "import agent_worktrees, os; print(os.path.dirname(agent_worktrees.__file__))" 2>$null | Out-String).Trim()
    $env:PYTHONPATH = $prevPP
    if ($pkgDir) {
        $ts = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        $repoRoot = Split-Path -Parent (Split-Path -Parent $PluginDir)
        $commit = ''; $branch = ''
        try {
            $commit = (git -C $repoRoot rev-parse HEAD 2>$null)
            $branch = (git -C $repoRoot rev-parse --abbrev-ref HEAD 2>$null)
        } catch { }
        if (-not $commit) { $commit = 'unknown' }
        if (-not $branch) { $branch = 'unknown' }
        $srcNorm = ($PluginDir -replace '\\', '/')
        $ver = '0.0.0'
        if (Test-Path $pyproj) {
            $verLine = Select-String -Path $pyproj -Pattern '^\s*version\s*=' | Select-Object -First 1
            if ($verLine) { $ver = ($verLine.Line -replace '.*=\s*"([^"]+)".*','$1') }
        }
        if ($SourceRuntimeIdentity) {
            $ver = $SrcVersion
            $commit = ($SourceRuntimeIdentity | ConvertFrom-Json).runtime_source.source_commit
            $branch = 'source'
        }
        $buildContent = @"
`"`"`"Build provenance -- auto-generated at deploy time. Do not edit.`"`"`"

from __future__ import annotations

BUILD_INFO: dict[str, str] = {
    "version": "$ver",
    "commit": "$commit",
    "branch": "$branch",
    "build_timestamp": "$ts",
    "source": "$srcNorm",
}
"@
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText((Join-Path $pkgDir '_build_info.py'), $buildContent, $utf8NoBom)
    } else {
        Write-ServiceWarn "Could not locate installed agent_worktrees -- build info not stamped"
    }

    Assert-SourceRuntime
    Write-ServiceOk "Package installed into venv"
    return $true
}

function Get-SignedBasePython {
    <# Return the path to a SAC-trusted (Authenticode-signed) base Python
       (>=3.11), or $null. Smart App Control blocks the unsigned uv-managed
       Python and the console-script trampoline .exe; building the venv from a
       signed base with `--copies` embeds a signed python.exe in the venv
       (Authenticode survives the copy), which SAC allows.

       Candidates are gathered from several sources because none is reliable on
       its own: the `py` launcher is absent on some Cloud PCs, so
       we also scan the well-known all-users / per-user install roots (where a
       signed `C:\Program Files\Python312\python.exe` lives) and any
       `python`/`python3` on PATH -- skipping the WindowsApps App Execution
       Alias, which is a 0-byte reparse stub, not a real interpreter. Each
       candidate is verified to be a real interpreter >=3.11 before its
       signature is checked. On ARM64 Windows, native ARM64 signed interpreters
       are preferred over x64/x86 emulated ones. #>
    $hostArch = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITEW6432')
    if (-not $hostArch) { $hostArch = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE') }
    $isArm64 = ($hostArch -eq 'ARM64')
    $getPeArch = {
        param([string]$Path)
        $fs = $null
        try {
            $fs = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
            $hdr = New-Object byte[] 64
            if ($fs.Read($hdr, 0, 64) -lt 64 -or $hdr[0] -ne 0x4D -or $hdr[1] -ne 0x5A) { return '' }
            $peOffset = [BitConverter]::ToInt32($hdr, 0x3C)
            if ($peOffset -lt 0 -or $peOffset -gt ($fs.Length - 6)) { return '' }
            [void]$fs.Seek($peOffset, [IO.SeekOrigin]::Begin)
            $sig = New-Object byte[] 6
            if ($fs.Read($sig, 0, 6) -lt 6 -or $sig[0] -ne 0x50 -or $sig[1] -ne 0x45 -or $sig[2] -ne 0 -or $sig[3] -ne 0) { return '' }
            switch ([BitConverter]::ToUInt16($sig, 4)) {
                0xAA64 { return 'ARM64' }
                0x8664 { return 'AMD64' }
                0x014C { return 'X86' }
                default { return '' }
            }
        } catch { return '' } finally { if ($null -ne $fs) { $fs.Dispose() } }
    }
    $cands = @()

    # 1. py launcher (when present) -- newest first; native ARM64 tag first on ARM64 hosts.
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in '3.13', '3.12', '3.11') {
            $selectors = if ($isArm64) { @("-$v-arm64", "-$v") } else { @("-$v") }
            foreach ($sel in $selectors) {
                $result = Invoke-NativeCapture {
                    & py $sel -c 'import sys;print(sys.executable)'
                }
                if ($result.ExitCode -eq 0 -and $result.Output) {
                    $cands += $result.Output
                }
            }
        }
    }

    # 2. Well-known install roots (all-users + per-user); newest version first.
    $roots = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, (Join-Path $env:LOCALAPPDATA 'Programs\Python'))
    foreach ($root in $roots) {
        if (-not $root) { continue }
        Get-ChildItem -Path $root -Filter 'Python3*' -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object {
                $exe = Join-Path $_.FullName 'python.exe'
                if (Test-Path $exe) { $cands += $exe }
            }
    }

    # 3. python / python3 on PATH, minus the WindowsApps alias reparse stub.
    foreach ($name in 'python', 'python3') {
        Get-Command $name -All -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -and $_.Path -notmatch '\\WindowsApps\\' } |
            ForEach-Object { $cands += $_.Path }
    }

    $emulatedFallback = $null
    foreach ($c in ($cands | Select-Object -Unique)) {
        if (-not (Test-Path $c)) { continue }
        # Must be a real interpreter >= 3.11 ...
        $result = Invoke-NativeCapture {
            & $c -c 'import sys;print(sys.version_info.major,sys.version_info.minor,sep=chr(46))'
        }
        $ver = if ($result.ExitCode -eq 0) { $result.Output } else { '' }
        if (-not ($ver -match '^(\d+)\.(\d+)$')) { continue }
        if ([int]$Matches[1] -lt 3 -or ([int]$Matches[1] -eq 3 -and [int]$Matches[2] -lt 11)) { continue }
        # ... and SAC-trusted (Authenticode Valid).
        try {
            if ((Get-AuthenticodeSignature $c).Status -eq 'Valid') {
                if ($isArm64) {
                    $peArch = & $getPeArch $c
                    if ($peArch -eq 'AMD64' -or $peArch -eq 'X86') {
                        if (-not $emulatedFallback) { $emulatedFallback = $c }
                        continue
                    }
                }
                return $c
            }
        } catch {}
    }
    return $emulatedFallback
}

function Invoke-UvVenvWithRetry {
    <#
    Create a venv via `uv` at $VenvDir, retrying a bounded number of times
    past the transient Windows file-handle race ("Access is denied" /
    "failed to persist temporary file" while uv renames the freshly-written
    python.exe into place -- typically AV/EDR real-time scanning briefly
    holding the file open), mirroring the signed-Python slot-clean retry in
    Deploy-Venv above. Only that transient-signature failure is retried; any
    other failure (e.g. uv missing/misconfigured) surfaces immediately
    without burning the retry budget. Returns the final Invoke-NativeCapture
    result (success or the last failure).
    #>
    param([Parameter(Mandatory)][string]$VenvDir)

    $transientPattern = 'Access is denied|failed to persist temporary file'
    $uvResult = $null
    for ($i = 0; $i -lt 3; $i++) {
        $args_ = @('venv', $VenvDir, '--python', '3.12', '--allow-existing')
        $uvResult = Invoke-NativeCapture { & uv @args_ }
        if ($uvResult.ExitCode -ne 0) {
            # Fallback: try without version constraint
            $args_ = @('venv', $VenvDir, '--allow-existing')
            $uvResult = Invoke-NativeCapture { & uv @args_ }
        }
        if ($uvResult.ExitCode -eq 0) { break }
        if ($uvResult.Output -notmatch $transientPattern) { break }
        if ($i -lt 2) {
            Write-ServiceWarn "uv venv creation hit a transient file-lock error -- retrying (attempt $($i + 2) of 3)..."
            Start-Sleep -Milliseconds 750
        }
    }
    return $uvResult
}

function Deploy-Venv {
    <# Create venv and install pyyaml via uv.

       $script:DeployVenvAlreadyComplete is reset here and set by the
       lease-protected re-check below: a concurrent process may have
       already finished building AND activating this exact slot while we
       waited for the lease (#5439) -- the pre-lease
       Test-SlotAlreadyComplete check every caller already does is a
       check-then-act gap on its own. Callers must check this flag after
       a $true return to tell "built fresh" apart from "already complete,
       nothing to do" (and so skip Deploy-Package in the latter case). #>
    $script:DeployVenvAlreadyComplete = $false

    # Acquire the exclusive build lease FIRST, before any slot inspection or
    # mutation below -- a competing installer could otherwise observe
    # $VenvPython after a lease holder creates it (and skip straight past
    # this function into concurrent package deployment), or remove an
    # in-progress slot out from under an active builder.
    if (-not (Wait-ForVersionedSlotLease)) {
        # Another live process still holds the exclusive build lease for
        # this exact version after the caller's full bounded wait
        # (AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC, default 180s) -- we do not
        # race it. $script:VersionedSlotLeaseFailureReason distinguishes
        # genuine, still-unresolved contention from any OTHER lease-file
        # failure (permission/path/storage) -- never attribute the latter
        # to "another process".
        if ($script:VersionedSlotLeaseFailureReason -and $script:VersionedSlotLeaseFailureReason -ne 'contention') {
            Write-ServiceErr "Could not acquire the build lease for runtime slot ($SrcVersion): $script:VersionedSlotLeaseFailureReason"
        } else {
            Write-ServiceErr "Another process is still building this runtime slot ($SrcVersion) after waiting -- refusing to race it. Re-run update once the other build finishes, or raise AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC if builds routinely take longer."
        }
        return $false
    }

    [void](Invoke-VersionedSlotClean)
    if ($script:RuntimeConstructionReuse) {
        $script:DeployVenvAlreadyComplete = $true
        return $true
    }

    # Re-check completeness NOW, under the just-acquired lease: see the
    # $script:DeployVenvAlreadyComplete doc comment above for why the
    # pre-lease check alone isn't enough.
    if (Test-SlotAlreadyComplete) {
        $script:DeployVenvAlreadyComplete = $true
        return $true
    }
    if ($VersionedRuntime -and $SrcVersion -ne 'dev' -and
        ((Test-Path -LiteralPath (Join-Path $VenvDir '.install-complete.json')) -or
         (Test-Path -LiteralPath (Join-Path $VenvDir '.install-complete.failed.json')))) {
        Write-ServiceErr "Completed runtime slot $SrcVersion cannot be rebuilt in place. Publish a new version or use the owned dev-slot workflow; repair requires a distinct healthy generation."
        return $false
    }

    # Validate the slot's liveness/cleanliness immediately after acquiring
    # the lease, UNCONDITIONALLY -- regardless of whether $VenvPython
    # already exists. An incomplete slot from a crashed prior build can
    # still contain a stale python.exe, which would otherwise let it skip
    # this check entirely and be deleted or handed to Deploy-Package without
    # ever confirming no live process still owns it.
    $slotClean = Invoke-VersionedSlotClean
    if (-not $slotClean) {
        # "Still in use" is typically a transient Windows file-handle race
        # (a just-exited process hasn't released the slot yet) -- retry
        # briefly before giving up.
        for ($i = 0; $i -lt 3 -and -not $slotClean; $i++) {
            Start-Sleep -Milliseconds 750
            $slotClean = Invoke-VersionedSlotClean
        }
    }
    if (-not $slotClean) {
        # A still-dirty slot after retries means another process may
        # genuinely own (or still be building into) $VenvDir right now.
        # Building ANYTHING here -- signed or unsigned -- races that
        # writer and risks a corrupted, partially-overlapping venv, which
        # is a worse outcome than failing this deploy and leaving the
        # previously-installed, working version in place untouched.
        # Signing status is irrelevant to this hazard (#5416): refuse to
        # write into a contended slot at all, rather than silently
        # downgrading to an unsigned uv-built interpreter (#2413).
        Write-ServiceErr "Runtime slot still in use after retries -- refusing to build into a possibly-contended slot: $VenvDir. This is a concurrent-writer safety guard, not a code-signing fallback. Re-run update once the prior process has exited."
        return $false
    }

    # Rebuild an existing venv whose python.exe is unsigned (Smart App Control
    # blocks it) when a signed base Python is available to rebuild from.
    if (Test-Path $VenvPython) {
        $sigStatus = try { (Get-AuthenticodeSignature $VenvPython).Status } catch { 'Unknown' }
        if ($sigStatus -ne 'Valid' -and (Get-SignedBasePython)) {
            Write-ServiceChanged "Existing venv python is unsigned (Smart App Control-incompatible) -- rebuilding from signed Python"
            try {
                Remove-Item -Recurse -Force $VenvDir -ErrorAction Stop
            } catch {
                Write-ServiceWarn "Could not remove existing venv (in use?): $_ -- keeping it"
            }
        }
    }

    # Create the venv. Prefer a SAC-trusted signed base Python via `--copies`
    # (the signed python.exe is embedded in the venv); fall back to uv when no
    # signed Python is present (fine on machines without Smart App Control).
    if (-not (Test-Path $VenvPython)) {
        $signedBase = Get-SignedBasePython
        $created = $false
        if ($signedBase) {
            $result = Invoke-NativeCapture {
                & $signedBase -m venv --copies $VenvDir
            }
            if ($result.ExitCode -eq 0 -and (Test-Path $VenvPython)) {
                $created = $true
                Write-ServiceOk "Venv created from signed Python ($signedBase)"
            } else {
                Write-ServiceWarn "Signed-Python venv creation failed -- falling back to uv"
            }
        }
        if (-not $created) {
            if (-not $signedBase) {
                Write-ServiceWarn "No signed system Python found -- using uv (unsigned). On Smart App Control machines, install python.org Python 3.11+ and re-run update."
            }
            # Run uv from a trusted CWD (SystemDrive root), never the profile
            # mount -- launching the WinGet uv.exe reparse shim with the profile
            # as CWD is blocked on SAC/profile-mount Cloud PCs ("untrusted mount
            # point").
            $prevLoc = Get-Location
            Set-Location "$env:SystemDrive\"
            try {
                $uvResult = Invoke-UvVenvWithRetry -VenvDir $VenvDir
            } finally {
                Set-Location $prevLoc
            }
            if ($uvResult.ExitCode -ne 0) {
                Write-ServiceErr "Failed to create venv: $($uvResult.Output)"
                return $false
            }
            Write-ServiceOk "Venv created at $VenvDir"
        }
    } else {
        Write-ServiceSkipped "Venv already exists at $VenvDir"
    }

    # Ensure pyvenv.cfg exists (uv can sometimes omit it)
    $pyvenvCfg = Join-Path $VenvDir 'pyvenv.cfg'
    if (-not (Test-Path $pyvenvCfg)) {
        $result = Invoke-NativeCapture {
            & $VenvPython -c 'import sys; print(sys.base_prefix)'
        }
        if ($result.ExitCode -eq 0 -and $result.Output) {
            $basePrefix = $result.Output
            @"
home = $basePrefix\Scripts
implementation = CPython
include-system-site-packages = false
prompt = .venv
"@ | Set-Content -Path $pyvenvCfg
            Write-ServiceChanged "Created missing pyvenv.cfg"
        }
    }

    Write-ServiceOk "Venv ready"
    return $true
}

function Deploy-VenvAndPackage {
    <# Shared by every call site that builds+installs the runtime. The
       completeness check happens EXACTLY ONCE, inside Deploy-Venv itself,
       under the lease it just acquired (#5439): a concurrent
       process could finish building AND activating this exact slot in the
       window between an outer, pre-lease check and actually acquiring the
       lease, so a check made before the lease can never be authoritative
       on its own. There is deliberately no second, OUTER pre-check as a
       "fast path" either: Test-SlotAlreadyComplete hashes the full payload
       tree, which is not cheap enough to pay twice on every call -- paying
       it exactly once, protected, is simultaneously correct and no slower
       than before. #>
    if (-not (Deploy-Venv)) { exit 1 }
    if ($script:DeployVenvAlreadyComplete) {
        Write-ServiceSkipped "Slot $SrcVersion already complete and unchanged -- skipping venv/package (re)install"
        return
    }
    if (-not (Deploy-Package)) { exit 1 }
}

function Deploy-PythonRuntime {
    $base = if ($WheelProfile) { $WheelPython } elseif ($BootstrapPython) {
        Get-BootstrapPython -ExcludeVenvDir
    } else { Get-SignedBasePython }
    if (-not $base) { $base = Get-BootstrapPython -ExcludeVenvDir }
    if (-not $base) {
        throw 'The Python-owned installer requires a base Python 3.11+ outside the target slot.'
    }
    $uvPath = if ($WheelProfile) { $WheelUv } else { Get-ApplicationPath -Name @('uv') }
    if (-not $WheelProfile -and ($Action -in @('repair', 'dev', 'dev-release') -or -not (Test-Path -LiteralPath (Join-Path $VenvDir '.install-complete.json')))) {
        if (-not (Ensure-Uv)) { throw 'Runtime construction requires uv.' }
        Ensure-UvIndex
        $uvPath = Get-ApplicationPath -Name @('uv')
    }
    if (-not $uvPath) { $uvPath = Join-Path $InstallDir 'tool\uv.exe' }
    $originPayload = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
        $env:COPILOT_PLUGIN_STAGED_FROM
    } else { $PluginDir.ToString() }
    if ($ContextualInstall) { Assert-ContextPublication }
    $resultDir = Join-Path $InstallDir '.installer-inputs'
    Ensure-InstallDir $resultDir
    $resultPath = Join-Path $resultDir ("result-$PID-" + [Guid]::NewGuid().ToString('N') + '.json')
    $modeArgs = @()
    if (-not $WheelProfile -and $Action -eq 'update' -and $env:AGENT_WORKTREES_TARGETED_UPDATE -ne '1') { $modeArgs += '--recover-adopted-manager' }
    if ($Action -in @('repair', 'dev', 'dev-release')) { $modeArgs = @('--mode', $Action) }
    $runtimeInputs = if ($Action -in @('repair', 'dev', 'dev-release')) { $RuntimeInputPlugin } else { $PluginDir.ToString() }
    if ($Owner) { $modeArgs += @('--owner', $Owner) }
    if ($InstallSource) { $modeArgs += @('--install-source', $InstallSource) }
    if ($WheelProfile) { $modeArgs += @('--wheel-profile', $WheelProfile, '--wheel-directory', $WheelDirectory) }
    if ($InstallSource -or $WheelProfile) {
        $modeArgs += @('--input-timeout', $InputTimeout.ToString([Globalization.CultureInfo]::InvariantCulture))
    }
    if ($Action -ne 'dev-release') {
        $scope = if ($Action -in @('install', 'update')) { 'wrappers' } else { 'resolvers' }
        $frontend = @{shell='ps1'; executable=(Get-Process -Id $PID).Path; scope=$scope} |
            ConvertTo-Json -Compress
        $modeArgs += @('--frontend', $frontend)
    }
    try {
        Assert-SourceRuntime
        $sourcePin = if ($SourceRuntimeIdentity) { $SourceRuntimeIdentity } else { '{}' }
        $arguments = @('-I', '-B', '-X', 'utf8', (Join-Path $ScriptDir 'runtime_install.py'),
            '--root', $InstallDir, '--plugin', $runtimeInputs,
            '--payload', $originPayload, '--uv', $uvPath, '--base-python', $base,
            '--result', $resultPath, '--expected-source-identity', $sourcePin) + $modeArgs
        $detail = Invoke-Hidden -FilePath $base -ArgList $arguments -StreamErrorOutput
        $runtimeExitCode = $LASTEXITCODE
        if ($detail) { Write-InstallerDiagnosticPresentation ($detail + [Environment]::NewLine) }
        if ($runtimeExitCode -eq 2) { exit 2 }
        if ($runtimeExitCode -ne 0) {
            $failureDetail = ''
            if ($runtimeExitCode -eq 1) {
                try {
                    $failedJson = Get-Content -LiteralPath $resultPath -Raw -Encoding UTF8 -ErrorAction Stop
                    if (-not $failedJson.TrimStart().StartsWith('{')) {
                        throw 'Lifecycle refusal result must be a JSON object'
                    }
                    $failedResult = $failedJson | ConvertFrom-Json -ErrorAction Stop
                    $refusal = $failedResult.installation_refused
                    $fields = @($refusal.PSObject.Properties.Name)
                    if (@($failedResult.PSObject.Properties.Name) -ccontains 'runtime_version' -and
                        $failedResult.runtime_version -is [string] -and $failedResult.runtime_version -and
                        $fields.Count -eq 4 -and @($fields | Where-Object {
                            $_ -cnotin @('version','settled','publication_committed','error')
                        }).Count -eq 0 -and
                        ($refusal.version -is [int] -or $refusal.version -is [long]) -and $refusal.version -eq 1 -and
                        $refusal.settled -is [bool] -and $refusal.settled -eq $true -and
                        $refusal.publication_committed -is [bool] -and
                        $refusal.error -is [string] -and -not [string]::IsNullOrWhiteSpace($refusal.error)) {
                        $committed = $refusal.publication_committed.ToString().ToLowerInvariant()
                        $failureDetail = " $($refusal.error) (publication_committed=$committed)."
                    }
                } catch { }
            }
            throw "Python runtime lifecycle failed (exit $runtimeExitCode).$failureDetail"
        }
        $result = Get-Content -LiteralPath $resultPath -Raw | ConvertFrom-Json
        if (-not $result.runtime_version -or -not $result.runtime_python) {
            throw 'Python runtime lifecycle returned an incomplete result.'
        }
        $script:SrcVersion = [string]$result.runtime_version
        if ($result.deployment_manifest_published -ne $true) {
            throw 'Python runtime lifecycle did not publish its installed deployment evidence.'
        }
        $script:PythonRuntimeManifestPublished = $true
        $script:PythonRuntimeHelpersPublished = (
            $result.PSObject.Properties['helpers_published'] -and $result.helpers_published -eq $true
        )
        $script:VenvPython = [string]$result.runtime_python
        $script:VenvDir = Split-Path -Parent (Split-Path -Parent $VenvPython)
        $script:LinkDir = $VenvDir
        $script:LinkPython = $VenvPython
        Write-ServiceOk "Python runtime $SrcVersion ready and transition settled (reused: $($result.reused))"
    } finally {
        Remove-Item -LiteralPath $resultPath -Force -ErrorAction SilentlyContinue
    }
}

function Publish-RuntimeFile {
    param([string]$Source, [string]$Destination, [switch]$NormalizedSameContent)
    if ((Get-Variable Action -ValueOnly -ErrorAction SilentlyContinue) -eq 'publish-runtime-helpers' -and
        $script:RuntimePublicationCopies) {
        $noop = if ($NormalizedSameContent) { '1' } else { '0' }
        $record = $Source + [char]0 + $Destination + [char]0 + '0' + [char]0 + $noop + [char]0
        [IO.File]::AppendAllText($script:RuntimePublicationCopies, $record, [Text.UTF8Encoding]::new($false))
        return
    }
    $tmp = Join-Path (Split-Path -Parent $Destination) (
        '.' + (Split-Path -Leaf $Destination) + '.' + [Guid]::NewGuid().ToString('N') + '.tmp')
    $copied = $false
    try {
        [IO.File]::Copy($Source, $tmp, $false)
        $copied = $true
        if ([IO.File]::Exists($Destination)) {
            [IO.File]::Replace($tmp, $Destination, [NullString]::Value)
        } else {
            [IO.File]::Move($tmp, $Destination)
        }
        if (-not [IO.File]::Exists($Destination) -or [IO.File]::Exists($tmp)) {
            throw "Runtime file did not replace its exact target: $Destination"
        }
    } catch {
        throw "Runtime file publication failed (${Destination}): $($_.Exception.Message)"
    } finally {
        if ($copied -and [IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) }
    }
}

function Deploy-Wrappers {
    <# Copy bootstrap scripts to ~/.agent-worktrees/bin/. The interactive
       mux launch-session/pane-wrapper scripts are no longer deployed here:
       Phase 3b Sub-slice 2a Step 2 (efforts/active/worktree-manager-control-
       plane/phase-3b-mux-relocation.md) completed the cutover to the
       relocated Worktree Manager copy as the one true implementation;
       agent-worktrees' own cmd_launch resolves that install live (or the
       direct, non-mux fallback) instead of an in-plugin copy. #>
    Ensure-InstallDir $BinDir

    if (-not (Deploy-RuntimeResolvers)) { return $false }

    # Deploy hook scripts, including the consolidated pre/post client and its fallback modules.
    foreach ($script in @('hook_resident_selection.py', 'resident-handover.ps1', 'resident-handover.sh', 'versioned_runtime.py', 'versioned_runtime_leases.py', 'versioned_runtime_construction.py', 'versioned_runtime_source.py', 'versioned_runtime_readiness.py', 'versioned_runtime_publication.py', 'killswitch_mutation.py', 'session-conduct.ps1', 'session-conduct.sh', 'session-machine.ps1', 'session-machine.sh', 'bootstrap-killswitch-json-query.awk', 'bootstrap-killswitch-uv.sh', 'bootstrap-killswitch-python-version.txt', 'bootstrap-killswitch-guard.ps1', 'bootstrap-killswitch-guard.sh', 'bootstrap-check.ps1', 'bootstrap-check.sh', 'project-hooks.ps1', 'project-hooks.sh', 'register-nudge.ps1', 'register-nudge.sh', 'register-session.ps1', 'register-session.sh', 'deregister-session.ps1', 'deregister-session.sh', 'footprint-paths.ps1', 'anchor-hygiene-check.ps1', 'anchor-hygiene-check.sh', 'provision-check.ps1', 'provision-check.sh', 'statelessness_guard.py', 'guarded_anchor_map.py', 'cross_repo_guard.py', 'posix_heredoc_parser.py', 'anchor_shell_parser.py', 'anchor_registry.py', 'anchor_write_guard.py', 'pr_supersede_guard.py', 'registry_root.py', 'nudge_status.py', 'bind_nudge.py', 'hook_runtime.py', 'hook_process_identity.py', 'hook_pre_relevance.py', 'hook_pre_policy.py', 'hook_policy_process.py', 'hook_lifecycle_runtime.py', 'hook_native_tool.py', 'hook_telemetry.py', 'native_source_context.py', 'pretool_killswitch.py', 'hook_client.py', 'path_first_guidance.py', 'session_catalog_consolidator.py', 'session_dynamic_guidance.py', 'managed_session.py', 'tool_call_forms.py', 'managed-session.ps1', 'managed-session.sh', 'execution_platform.py', 'managed_project_identity.py', 'remote_identity.py', 'hook-read-policy.json', 'versioned_runtime_native.ps1', 'pre-tool-hook.ps1', 'post-tool-hook.ps1', 'hook-facts.ps1', 'terminal_probe.py', 'bind-nudge.sh', 'bind-nudge.ps1')) {
        $src = Join-Path $ScriptDir $script
        if ($script -eq 'native_source_context.py') {
            $src = Join-Path $PluginDir "src/agent_worktrees/$script"
        }
        $dst = Join-Path $BinDir $script
        if (Test-Path -LiteralPath $src) {
            Publish-RuntimeFile $src $dst
            Write-ServiceOk "Hook: $script"
        }
    }

    # Deploy the session-conduct data fragments (scripts/conduct/*.md) that the
    # session-conduct sessionStart hook emits as additionalContext, cwd-gated.
    # This replaces the per-project *.instructions.md deploy for these generic
    # fragments (dotfiles#1053 / effort instructions-to-hooks).
    $ConductSrc = Join-Path $ScriptDir 'conduct'
    if (Test-Path -LiteralPath $ConductSrc) {
        $ConductDst = Join-Path $BinDir 'conduct'
        Ensure-InstallDir $ConductDst
        foreach ($frag in (Get-ChildItem -LiteralPath $ConductSrc -Filter '*.md' -File)) {
            Publish-RuntimeFile $frag.FullName (Join-Path $ConductDst $frag.Name)
            Write-ServiceOk "Conduct: $($frag.Name)"
        }
    }

    # Deploy normalized setup and optional machine-settings reconciliation.
    # Mirrors installer.py deploy_wrappers().
    $ScriptsDir = Join-Path $InstallDir 'scripts'
    Ensure-InstallDir $ScriptsDir
    foreach ($setup in @(
        'default-setup.ps1',
        'native-seed-boundary.ps1',
        'native-seed-process.ps1',
        'native-seed-process.cs',
        'native-seed-reply.sh',
        'native-seed-boundary.sh',
        'native-seed-setup.sh',
        'default-setup.sh',
        'launch-command.ps1',
        'launch-command.sh',
        'reconcile-machine-settings.ps1',
        'reconcile-machine-settings.sh'
    )) {
        $src = Join-Path $ScriptDir $setup
        $dst = Join-Path $ScriptsDir $setup
        if (Test-Path -LiteralPath $src) {
            Publish-RuntimeFile $src $dst
            Write-ServiceOk "Session script: $setup"
        }
    }

    return $true
}

function Deploy-RuntimeResolvers {
    <# Atomically install the runtime-owned helpers used by payload-local shims. #>
    Assert-SourceRuntime
    Ensure-InstallDir $BinDir
    foreach ($resolver in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        $src = Join-Path $ScriptDir $resolver
        if (-not (Test-Path -LiteralPath $src)) {
            Write-ServiceErr "Runtime resolver source not found: $src"
            return $false
        }
    }
    foreach ($resolver in @('resolve-runtime.ps1', 'resolve-runtime.sh')) {
        $src = Join-Path $ScriptDir $resolver
        $dst = Join-Path $BinDir $resolver
        Publish-RuntimeFile $src $dst
        Write-ServiceOk "Runtime resolver: $resolver"
    }
    $terminalHostSrc = Join-Path $PluginDir 'bin\terminal-launch.ps1'
    if (Test-Path -LiteralPath $terminalHostSrc -PathType Leaf) {
        Publish-RuntimeFile $terminalHostSrc (Join-Path $BinDir 'terminal-launch.ps1')
        $scriptsDest = Join-Path $InstallDir 'scripts'
        Ensure-InstallDir $scriptsDest
        foreach ($dep in @('daemon_instances.ps1', 'daemon_instance_runtime.pyz')) {
            $depSrc = Join-Path $ScriptDir $dep
            if (Test-Path -LiteralPath $depSrc -PathType Leaf) {
                Publish-RuntimeFile $depSrc (Join-Path $scriptsDest $dep)
            }
        }
        Write-ServiceOk 'Runtime terminal host: terminal-launch.ps1'
    }
    return $true
}

function Deploy-Binstub {
    <# Generate the project-specific binstub in ~/.local/bin/.
       Every path routes through the installed user-side command. #>
    Ensure-InstallDir $LocalBin

    # Reserved-name guard (belt-and-suspenders with the ProjectName resolution
    # above): a project stub for `agent-worktrees` writes agent-worktrees.{cmd,
    # ps1} -- the SAME paths as the global shims -- clobbering them with a
    # self-`--project` binstub. Never overwrite the global command.
    if ($ProjectName -eq 'agent-worktrees') {
        Write-ServiceWarn "Refusing to deploy project binstub for reserved runtime name 'agent-worktrees' (global command owned by Deploy-GlobalBinstub)"
        return
    }

    $userCmd = Join-Path $LocalBin 'agent-worktrees.cmd'
    $userPs1 = Join-Path $LocalBin 'agent-worktrees.ps1'
    $content = @"
@echo off
rem agent-worktrees project binstub
set "PYTHONUTF8=1"
set "AGENT_WORKTREES_LAUNCH_ID=$ProjectName-%RANDOM%-%RANDOM%"
"$userCmd" --project $ProjectName %*
exit /b %ERRORLEVEL%
"@
    $dst = Join-Path $LocalBin "$ProjectName.cmd"
    Set-Content -Path $dst -Value $content -NoNewline

    # Primary .ps1 (PowerShell prefers it over .cmd).
    $ps1Content = (@'
# agent-worktrees project binstub
$env:PYTHONUTF8 = '1'
$env:AGENT_WORKTREES_LAUNCH_ID = '%%PROJECT%%-' + [guid]::NewGuid().ToString('N')
& '%%COMMAND%%' --project '%%PROJECT%%' @args
exit $LASTEXITCODE
'@).Replace('%%PROJECT%%', $ProjectName).Replace(
        '%%COMMAND%%',
        $userPs1.Replace("'", "''")
    )
    $ps1Dst = Join-Path $LocalBin "$ProjectName.ps1"
    [System.IO.File]::WriteAllText($ps1Dst, $ps1Content, (New-Object System.Text.UTF8Encoding($false)))
    Write-ServiceOk "Binstub: $ps1Dst (+ .cmd fallback)"
}


function Deploy-GlobalBinstub {
    <# Deploy the project-agnostic ~/.local/bin/agent-worktrees.{ps1,cmd} from
       the plugin's static bin/agent-worktrees.{ps1,cmd}. Runs as its own early
       step (not buried in WT shortcut handling) so the SAC-safe launcher is
       always refreshed on install/update.

       The .ps1 is the primary entry point: PowerShell resolves a .ps1
       (ExternalScript) ahead of a .cmd (Application) in the same dir, and
       @args forwards argv verbatim. The .cmd is kept as a fallback for callers
       that cannot resolve a .ps1 (cmd.exe, `cmd /c` Windows Terminal profiles,
       ssh launchers).

       Skip the copy when on-disk content already matches (newline-normalized):
       running the global stub while overwriting it with a different-length
       file corrupts cmd.exe's byte-offset read (issue #13). #>
    if ((Get-Variable PythonRuntimeHelpersPublished -Scope Script -ValueOnly -ErrorAction SilentlyContinue) -eq $true) { return }
    Assert-SourceRuntime
    Ensure-InstallDir $LocalBin
    foreach ($name in @(
        'update_controller_probe.py',
        'installation-context\shell-caller-owned.ps1',
        'installation-context\daemon_instance_runtime.pyz'
    )) {
        $src = Join-Path $ScriptDir $name
        $dst = Join-Path $BinDir $name
        Ensure-InstallDir (Split-Path -Parent $dst)
        Publish-RuntimeFile $src $dst
    }
    foreach ($name in @('agent-worktrees-update-entry.sh', 'agent-worktrees-update-entry.ps1', 'agent-worktrees-update-json.awk', 'agent-worktrees.ps1', 'agent-worktrees.cmd', 'agent-worktrees')) {
        $src = Join-Path $PluginDir "bin\$name"
        if ($name -eq 'agent-worktrees-update-json.awk') {
            $src = Join-Path $ScriptDir 'installation-context\json-query.awk'
        }
        $dst = Join-Path $LocalBin $name
        if (Test-Path -LiteralPath $src) {
            if ((Get-Variable Action -ValueOnly -ErrorAction SilentlyContinue) -eq 'publish-runtime-helpers' -and
                $script:RuntimePublicationCopies) {
                Publish-RuntimeFile $src $dst -NormalizedSameContent
                continue
            }
            if (Test-Path -LiteralPath $dst -PathType Container) { throw "Global binstub target is a directory: $dst" }
            $srcNorm = ([System.IO.File]::ReadAllText($src)) -replace "`r`n", "`n" -replace "`r", "`n"
            $dstNorm = if (Test-Path -LiteralPath $dst) { ([System.IO.File]::ReadAllText($dst)) -replace "`r`n", "`n" -replace "`r", "`n" } else { $null }
            if ($srcNorm -cne $dstNorm) {
                Publish-RuntimeFile $src $dst
                Write-ServiceOk "Global binstub: $dst"
            } else {
                Write-ServiceSkipped "Global binstub up to date: $dst"
            }
        }
    }
}


function Deploy-Config {
    <# Write config.yaml to the project dir if missing (or Force). Returns $true if written. #>
    param([string]$Machine)

    # Global machine-wide config first (the user-owned base tier).
    $globalPath = Join-Path $InstallDir 'config.yaml'
    if (-not (Test-Path $globalPath)) {
        $srcRootG = if ($RepoDir) { Split-Path -Parent $RepoDir } else { '' }
        @"
# ~/.agent-worktrees/config.yaml
# GLOBAL machine-wide agent-worktrees config (lowest precedence tier).
#
# Machine-wide defaults shared across every project on this machine. Per-repo
# settings layer on top: <anchor>/.agent-worktrees/config.yaml (the repo's own
# config) then ~/.<project>/config.yaml (machine-local override).

srcroot: $srcRootG
machine: $Machine
platform: windows

# Copilot backend profiles -- machine-wide (Tab to cycle in the picker).
# User-authored; uncomment and edit. Example:
# copilot_profiles:
#   - name: cloud
#     label: "Cloud (GitHub)"
"@ | Set-Content -Path $globalPath
        Write-ServiceChanged "Written global config: $globalPath"
    } else {
        # User-owned: scaffolded once, then never overwritten (not even -Force).
        Write-ServiceSkipped "Global config exists at $globalPath (user-owned, left as-is)"
    }

    $configPath = Join-Path $ProjectDir 'config.yaml'
    if ((Test-Path $configPath) -and -not $Force) {
        Write-ServiceSkipped "Config exists at $configPath (use -Force to overwrite)"
        return $false
    }

    if (-not $RepoDir) {
        Write-ServiceSkipped "Config generation skipped (no repo detected -- set CWD to the repo or create config.yaml manually)"
        return $false
    }

    $worktreeRoot = "$RepoDir.worktrees"

    # Resolve this machine's display name (selection vocabulary) so the seeded
    # self·agent diagonal matches the Picker's roster axes. Falls back to the
    # machine key when machines.yaml has no entry.
    $seedDisplay = $Machine
    $myYaml = if ($RepoDir) { Join-Path $RepoDir 'machines.yaml' } else { $null }
    if ($myYaml -and (Test-Path $myYaml)) {
        try {
            $md = (& $VenvPython -c "import yaml, json, sys; print(json.dumps(yaml.safe_load(open(sys.argv[1], encoding='utf-8'))))" $myYaml 2>$null) | ConvertFrom-Json
            if ($md.machines -and $md.machines.PSObject.Properties[$Machine] -and $md.machines.$Machine.display_name) {
                $seedDisplay = $md.machines.$Machine.display_name
            }
        } catch { }
    }

    @"
# ~/.$ProjectName/config.yaml
# Machine-local config for $ProjectName (overrides + machine paths only).
# Machine-wide defaults -> ~/.agent-worktrees/config.yaml.
# Repo settings may live in-repo -> <anchor>/.agent-worktrees/config.yaml.

repo_name: $ProjectName

repos:
  ${ProjectName}:
    anchor: $RepoDir
    # worktree_root defaults to $worktreeRoot -- a sibling
    # <anchor>.worktrees dir, matching Copilot CLI's /worktree layout.
    # Uncomment and set an absolute path to override.
    remote: origin

# terminal_profiles -- this machine's terminal-profile column (the Picker's
# Profiles grid). Seeded with the locked self-agent diagonal only; add other
# targets via the Picker's Profiles view or `$ProjectName profiles apply`.
terminal_profiles:
  - {machine: $seedDisplay, env: Win, kind: agent}
"@ | Set-Content -Path $configPath
    Write-ServiceChanged "Written config: $configPath"
    return $true
}

function Deploy-TerminalScripts {
    <# Deploy the psmux-path helper + relinquish the legacy global psmux
       config. The per-session options/opt-in keybind scripts
       (session-options.ps1, apply-mux-keybinds.ps1, psmux-passthrough.conf)
       were relocated to Worktree Manager in Phase 3b Sub-slice 2a Step 2
       (efforts/active/worktree-manager-control-plane/phase-3b-mux-relocation.md)
       along with the launch-session.ps1 they configure; agent-worktrees no
       longer deploys its own copies. Mirrors install.sh deploy_terminal_scripts. #>
    Ensure-InstallDir $BinDir
    $psmuxPathHelper = Join-Path $PluginDir 'scripts\psmux-path.ps1'
    if (Test-Path -LiteralPath $psmuxPathHelper) {
        Copy-Item $psmuxPathHelper (Join-Path $BinDir 'psmux-path.ps1') -Force
        Write-ServiceOk "Terminal script: psmux-path.ps1"
    }

    # Relinquish the legacy installer-owned ~/.psmux.conf. Earlier versions
    # deployed a fully-managed global config (status bar + keybinds) and
    # drift-overwrote it; the per-session model makes that file obsolete and its
    # global status bar would double up with the per-session one. Only remove it
    # when it is unmistakably OUR old managed file (header match) -- never a
    # user's personal config, nor an opt-in apply-mux-keybinds.ps1 block.
    $psmuxConf = Join-Path $env:USERPROFILE '.psmux.conf'
    if (Test-Path $psmuxConf) {
        $head = (Get-Content -LiteralPath $psmuxConf -TotalCount 5 -ErrorAction SilentlyContinue) -join "`n"
        if ($head -match 'Deployed by agent-worktrees installer') {
            Remove-Item $psmuxConf -Force -ErrorAction SilentlyContinue
            Write-ServiceChanged "Relinquished legacy psmux config ($psmuxConf) - now configured per-session"
        }
    }
}

function Ensure-PsmuxSshSafe {
    <# `winget install marlocarlo.psmux` registers psmux as an App-Execution-Alias
       reparse shim at %LOCALAPPDATA%\Microsoft\WinGet\Links\psmux.exe. Windows
       refuses to run that shim over a NON-interactive network logon ("the path
       cannot be traversed because it contains an untrusted mount point"), so
       `psmux` is unusable when a worktree session is driven over SSH -- e.g. the
       dtssh interactive reach or an agent-bridge dispatch landing as a
       piped/NoProfile pwsh. (Same reparse-shim wall the WinGet uv.exe install
       hits.)

       Fix: select the newest compatible REAL binary from the WinGet packages
       or the agent-worktrees side-by-side root, remove every stale
       marlocarlo.psmux package and side-by-side version directory from User
       and process PATH, and put that directory first. This does not mutate
       any package or server, so it remains safe while existing sessions are
       live. #>
    $packageRoot = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
    $helper = Join-Path $PSScriptRoot 'psmux-path.ps1'
    if (-not (Test-Path -LiteralPath $helper)) {
        Write-ServiceWarn "psmux: PATH repair helper missing at $helper"
        return
    }
    . $helper
    $sideBySideRoot = Get-AwPsmuxSideBySideRoot
    $selected = Find-AwCompatiblePsmuxPackageBinary `
        -PackageRoot $packageRoot -SideBySideRoot $sideBySideRoot
    if (-not $selected) {
        Write-ServiceWarn "psmux: no compatible WinGet package or side-by-side binary was found; User PATH was not changed"
        return
    }

    $userPath = Get-CopilotPersistentEnvironmentVariable -Name 'Path' -Target 'User'
    if (-not $userPath) { $userPath = '' }
    $repair = Repair-AwPsmuxPath -SelectedDirectory $selected.Directory `
        -UserPath $userPath -ProcessPath $env:Path -PackageRoot $packageRoot `
        -SideBySideRoot $sideBySideRoot
    if ($repair.UserChanged) {
        Set-CopilotPersistentEnvironmentVariable -Name 'Path' -Value $repair.UserPath -Target 'User'
        Write-ServiceChanged "psmux: selected compatible $($selected.Version) binary and removed stale psmux dirs from User PATH (SSH-safe): $($selected.Directory)"
    }
    $env:Path = $repair.ProcessPath

    # PATH can expose the selected package binary plus a WinGet link/older
    # package. Get-Command then returns an array; select the actual winner before
    # passing Source to scalar -Path parameters.
    $resolved = Get-Command psmux -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    $resolvedVersion = if ($resolved) {
        Get-AwPsmuxBinaryVersion -Path $resolved.Source
    } else {
        $null
    }
    if (-not $resolved -or
        (ConvertTo-AwNormalizedPath $resolved.Source) -ne
            (ConvertTo-AwNormalizedPath $selected.Path) -or
        $resolvedVersion -ne $selected.Version) {
        throw "psmux PATH repair failed current-process verification: resolved '$($resolved.Source)' version '$resolvedVersion', expected '$($selected.Path)' version '$($selected.Version)'"
    }

    $env:AW_PSMUX_EXPECTED_VERSION = $selected.Version
    try {
        $verify = '$cmd = Get-Command psmux -CommandType Application -ErrorAction Stop | Select-Object -First 1; ' +
            '$out = (& $cmd.Source --help 2>&1 | Select-Object -First 1) | Out-String; ' +
            '$pattern = "(?<![0-9.])" + [regex]::Escape($env:AW_PSMUX_EXPECTED_VERSION) + "(?![0-9.])"; ' +
            'if ($out -notmatch $pattern) { exit 1 }'
        $encodedVerify = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($verify))
        & pwsh.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand $encodedVerify
        if ($LASTEXITCODE -ne 0) {
            throw "psmux PATH repair failed NoProfile/SSH-style verification for version $($selected.Version)"
        }
    } finally {
        Remove-Item Env:AW_PSMUX_EXPECTED_VERSION -ErrorAction SilentlyContinue
    }
    Write-ServiceOk "psmux resolves and runs compatible version $($selected.Version) in current and NoProfile/SSH-style shells"
}

function Resolve-AwPsmuxBin {
    <# WinGet installs psmux as a 0-byte App Execution Alias reparse stub under
       %LOCALAPPDATA%\Microsoft\WinGet\Links\psmux.exe that PowerShell 7.4.x
       cannot launch -- a native `& psmux ...` throws a terminating error
       ("StandardOutputEncoding is only supported when standard output is
       redirected"). Resolve the stub to the real
       ...\WinGet\Packages\...\psmux.exe so native launches work on any pwsh
       version (pwsh >=7.5 launches the stub fine too). #>
    param($Cmd)
    if (-not $Cmd) { return 'psmux' }
       $helper = Join-Path $PSScriptRoot 'psmux-path.ps1'
       if (Test-Path -LiteralPath $helper) {
           . $helper
           $desired = Find-AwCompatiblePsmuxPackageBinary `
               -PackageRoot (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages') `
               -SideBySideRoot (Get-AwPsmuxSideBySideRoot)
           if ($desired) { return $desired.Path }
       }
       $src = $Cmd.Source
    try {
        $item = Get-Item -LiteralPath $src -ErrorAction Stop
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -eq 0) {
            $real = Get-ChildItem -LiteralPath (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages') `
                -Recurse -Filter 'psmux.exe' -ErrorAction SilentlyContinue |
                Select-Object -First 1 -ExpandProperty FullName
            if ($real) { return $real }
        }
    } catch {}
    return $src
}

function Ensure-Psmux {
    <# Ensure psmux 3.4.0 or newer for new launches. Legacy providers remain
       observable while their sessions are live. Missing or incompatible versions are
       installed/upgraded to the preferred version. The
       installer deliberately does not own the machine's winget pin -- an
       adopting machine-state package may pin an exact validated version.
       Replacement happens only when no live sessions exist, because refreshing
       the portable package
       tears down the running psmux server and every attached session. While
       provider activity is live or unknown, the required version is installed
       side by side under the agent-worktrees psmux root instead; the older
       provider keeps serving its sessions and new sessions use the newer
       client (see visions/installer/README.md#authoritative-runtime-replacement). #>
    $installVersion = '3.4.0'
    $helper = Join-Path $PSScriptRoot 'psmux-path.ps1'
    if (-not (Test-Path -LiteralPath $helper)) {
        Write-ServiceWarn "psmux compatibility cannot be validated because the helper is missing -- not replacing it"
        return
    }
    . $helper
    if (-not (Get-Command Get-AwPsmuxBinaryVersion -ErrorAction SilentlyContinue) -or
        -not (Get-Command Test-AwPsmuxVersionCompatible -ErrorAction SilentlyContinue) -or
        -not (Get-Command Get-AwPsmuxSessionState -ErrorAction SilentlyContinue) -or
        -not (Get-Command Install-AwPsmuxSideBySide -ErrorAction SilentlyContinue)) {
        Write-ServiceWarn "psmux compatibility cannot be validated because the helper is unavailable -- not replacing it"
        return
    }
    if (-not (Get-Command psmux -ErrorAction SilentlyContinue)) {
        $sessionState = Get-AwPsmuxSessionState -Path 'psmux.exe'
        if (-not $sessionState.Known -or $sessionState.Sessions.Count -gt 0) {
            Install-AwPsmuxSideBySideForUpdate -Version $installVersion `
                -Reason "psmux is unavailable on PATH, but provider activity is present or unknown -- not replacing the package"
            return
        }
        Write-Host "  Installing psmux $installVersion (terminal multiplexer)..."
        & winget install --id marlocarlo.psmux --version $installVersion --exact `
            --accept-source-agreements --accept-package-agreements 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) {
            Write-ServiceOk "psmux $installVersion installed"
        } else {
            Write-ServiceWarn "psmux install failed - sessions will launch without multiplexing"
        }
        Ensure-PsmuxSshSafe
        return
    }
    $muxBin = Resolve-AwPsmuxBin (Get-Command psmux -ErrorAction SilentlyContinue)
    $psmuxVer = Get-AwPsmuxBinaryVersion -Path $muxBin
    $psmuxDisplay = if ($psmuxVer) { $psmuxVer } else { '<unknown>' }
    $compatible = Test-AwPsmuxVersionCompatible -Version $psmuxVer
    if (-not $compatible) {
        $sessionState = Get-AwPsmuxSessionState -Path $muxBin
        if (-not $sessionState.Known) {
            Install-AwPsmuxSideBySideForUpdate -Version $installVersion `
                -Reason "psmux $psmuxDisplay is incompatible, but live-session state could not be determined -- not replacing it"
            return
        } elseif ($sessionState.Sessions.Count -gt 0) {
            Install-AwPsmuxSideBySideForUpdate -Version $installVersion `
                -Reason "psmux $psmuxDisplay is incompatible. $($sessionState.Sessions.Count) live session(s) present -- not replacing it now (that would kill them)"
            return
        } else {
            Write-ServiceChanged "psmux $psmuxDisplay is incompatible -- refreshing the portable package"
            & winget install --id marlocarlo.psmux --version $installVersion --exact `
                --uninstall-previous --force --accept-source-agreements `
                --accept-package-agreements 2>&1 | Out-Null
            $selected = Find-AwCompatiblePsmuxPackageBinary `
                -PackageRoot (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages') `
                -SideBySideRoot (Get-AwPsmuxSideBySideRoot)
            if ($selected) {
                Write-ServiceOk "psmux upgraded to compatible version $($selected.Version)"
            } else {
                Write-ServiceWarn "psmux refresh attempted but no compatible installed binary was found"
            }
        }
    } else {
        Write-ServiceOk "psmux available ($psmuxDisplay; compatible)"
    }
    Ensure-PsmuxSshSafe
}

function Install-AwPsmuxSideBySideForUpdate {
    <# Live or unknown provider activity blocks package replacement. Install
       the required version beside the old one, then select it on PATH. The
       old provider and its sessions are not stopped or changed. #>
    param(
        [Parameter(Mandatory)][string]$Version,
        [Parameter(Mandatory)][string]$Reason
    )
    $root = Get-AwPsmuxSideBySideRoot
    Write-ServiceChanged "$Reason; installing psmux $Version side by side under $root"
    $result = Install-AwPsmuxSideBySide -Version $Version -Root $root
    if ($result.Status -in @('installed', 'present')) {
        Write-ServiceOk "psmux $($result.Version) is available side by side at $($result.Directory); existing sessions were not changed"
    } else {
        Write-ServiceWarn "psmux side-by-side install did not complete: $($result.Message). Existing sessions were not changed; new sessions stay blocked until a compatible psmux is available."
    }
    Ensure-PsmuxSshSafe
}

# Helper: check if a WSL binstub actually exists on disk
function Test-WslBinstubExists {
    param(
        [string]$Name,
        [string]$Distro
    )
    if (-not (Test-WslAvailable)) { return $false }
    $args_ = if ($Distro) {
        @('-d', $Distro, '--', 'bash', '-c', "test -x `"`$HOME/.local/bin/$Name`"")
    } else {
        @('--', 'bash', '-c', "test -x `"`$HOME/.local/bin/$Name`"")
    }
    $r = Invoke-WslWithTimeout -Arguments $args_
    return $r.Success
}

# Helper: detect the default WSL distro name
function Get-WslDefaultDistro {
    if (-not (Test-WslAvailable)) { return $null }
    $r = Invoke-WslWithTimeout -Arguments @('-l', '-q')
    if (-not $r.Success) { return $null }
    $name = ($r.Output -replace "`0", '') -split "`n" | Where-Object { $_ -match '\S' } | Select-Object -First 1
    $name = $name.Trim()
    if ($name) { return $name }
    return $null
}

# Build-TerminalFragment (PowerShell) RETIRED: the Windows Terminal fragment
# is now generated by the single Python source of truth
# (agent_worktrees.terminal_fragment). Deploy-Shortcuts captures its JSON via
# `agent_worktrees terminal-fragment --machine <key>`. This kills the PS/Python
# generator drift that silently dropped Terminal profiles.

function Sync-TerminalState {
    <# Synchronize WT settings.json and state.json after a fragment regeneration.

       When the fragment changes, two WT state files need cleanup:

       1. settings.json -- cached fragment-sourced profiles with stale GUIDs
          must be removed so they don't persist as ghost entries.

       2. state.json -- the generatedProfiles array tracks every profile GUID
          WT has ever seen from fragments.  If a GUID is in generatedProfiles
          but absent from both the fragment and settings.json, WT interprets
          this as "user intentionally deleted this profile" and hides it.
          We must remove stale GUIDs and newly-added GUIDs from this list so
          WT rediscovers them fresh on next launch. #>
    param(
        [string[]]$OldFragmentGuids = @(),
        [string[]]$NewFragmentGuids = @(),
        [string[]]$ChangedGuids = @()
    )

    # Warn if WT is running -- state.json changes may be overwritten on WT exit
    $wtProc = Get-Process -Name WindowsTerminal -ErrorAction SilentlyContinue
    if ($wtProc) {
        Write-ServiceWarn "Windows Terminal is running -- close it fully and re-run update for new profiles to appear"
    }

    # --- state.json: generatedProfiles ---
    $statePath = Join-Path $env:LOCALAPPDATA 'Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState\state.json'

    # Stale = OUR previous fragment GUIDs no longer emitted -> WT should forget
    # them. Hoisted out of the state block so it is always defined (the
    # Clean-TerminalSettingsJson call below references it even when state.json
    # is absent).
    $staleGuids = @($OldFragmentGuids | Where-Object { $_ -notin $NewFragmentGuids })

    # GUIDs WT has actually materialized into settings.json right now. The
    # convergent invariant (dotfiles#601): any CURRENT fragment GUID that WT has
    # NOT materialized must be pruned from generatedProfiles so WT re-discovers
    # it. This is idempotent -- it heals every run regardless of update history,
    # unlike the retired "newly added since the previous fragment" delta, which
    # only fired on a one-time transition and so left a profile hidden forever
    # once that single cleanup was lost to the WT-running race warned about
    # above ("every update makes the fragments worse").
    $settingsGuids = Get-SettingsProfileGuids
    $notMaterialized = @($NewFragmentGuids | Where-Object { $_ -notin $settingsGuids })

    # GUIDs from EVERY installed fragment (ours + any other extension's), so
    # orphan reclamation never touches a GUID some live fragment still emits.
    $allFragGuids = Get-AllFragmentGuids

    if (Test-Path $statePath) {
        try {
            $state = Get-Content $statePath -Raw | ConvertFrom-Json
            if ($state.generatedProfiles) {
                $genProfiles = @($state.generatedProfiles)
                $before = $genProfiles.Count

                # Reclaim OUR accumulated orphans (dotfiles#601): a
                # generatedProfiles GUID that WT has NOT materialized
                # (not in settings), that NO installed fragment emits, and that
                # is NOT an RFC v4/v5 GUID. Our New-StableGuid builds a GUID from
                # raw SHA-256 bytes without setting the version bits, so it is
                # v4/v5 only ~1/8 of the time; WT's own built-in generators
                # (WSL/Azure/default shells) mint v5 and hand-added profiles are
                # v4. Excluding v4/v5 therefore drains our leftover cruft while
                # NEVER resurrecting a WSL/Azure profile the user deliberately
                # deleted (see Test-IsV4OrV5Guid). Foreign-safe by construction.
                $reclaimOrphans = @($genProfiles | Where-Object {
                    $g = $_.ToLower()
                    ($g -notin $settingsGuids) -and
                    ($g -notin $allFragGuids) -and
                    (-not (Test-IsV4OrV5Guid $g))
                })

                # Remove: stale (dropped from the fragment) + not-materialized
                # (WT is hiding a live fragment profile) + changed (same GUID,
                # new content -> force rediscovery) + our reclaimable orphans.
                # Unchanged, materialized GUIDs stay, preserving user
                # customizations; foreign GUIDs are never touched.
                $removeSet  = @(@($staleGuids) + @($notMaterialized) + @($ChangedGuids) + @($reclaimOrphans) | ForEach-Object { $_.ToLower() } | Sort-Object -Unique)

                if ($removeSet.Count -gt 0) {
                    $state.generatedProfiles = @($genProfiles | Where-Object {
                        $_.ToLower() -notin $removeSet
                    })
                    $after = @($state.generatedProfiles).Count
                    if ($after -ne $before) {
                        $state | ConvertTo-Json -Depth 10 | Set-Content $statePath -Encoding UTF8
                        $reclN = @($reclaimOrphans).Count
                        $suffix = if ($reclN -gt 0) { " ($reclN orphan(s) reclaimed)" } else { "" }
                        Write-ServiceChanged "Cleaned $($before - $after) GUID(s) from WT state.json generatedProfiles$suffix"
                    }
                }
            }
        } catch {
            Write-ServiceWarn "Could not update WT state.json: $_"
        }
    }

    # --- settings.json: stale cached profiles ---
    Clean-TerminalSettingsJson -StaleGuids @(@($staleGuids) + @($ChangedGuids) | Sort-Object -Unique) -NewFragmentGuids $NewFragmentGuids
}

function Test-IsV4OrV5Guid {
    <# Whether a GUID's RFC-4122 version nibble is 4 (random) or 5 (SHA-1) --
       the shapes WT's built-in dynamic generators and hand-added profiles use.
       Our New-StableGuid emits raw-hash GUIDs whose version nibble is ~uniform,
       so this cheaply distinguishes "almost certainly foreign" (v4/v5) from
       "probably ours" for foreign-safe orphan reclamation. The version nibble
       is the first hex digit of the third dash-group: xxxxxxxx-xxxx-Nxxx-... #>
    param([string]$Guid)
    $s = ($Guid -replace '[{}]', '')
    $parts = $s.Split('-')
    if ($parts.Count -lt 3 -or [string]::IsNullOrEmpty($parts[2])) { return $false }
    return ($parts[2][0] -eq '4' -or $parts[2][0] -eq '5')
}

function Get-AllFragmentGuids {
    <# Lower-cased union of profile GUIDs across EVERY installed Windows Terminal
       fragment (ours + any other extension's), so orphan reclamation never
       prunes a GUID a live fragment still emits. Returns @() when no fragments
       are present. #>
    $fragRoot = Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments'
    if (-not (Test-Path $fragRoot)) { return @() }
    $out = @()
    Get-ChildItem $fragRoot -Recurse -File -Filter *.json -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            $frag = Get-Content $_.FullName -Raw | ConvertFrom-Json
            if ($frag.profiles) {
                $out += @($frag.profiles | Where-Object { $_.PSObject.Properties['guid'] } | ForEach-Object { $_.guid.ToLower() })
            }
        } catch { }
    }
    return @($out | Sort-Object -Unique)
}

function Get-SettingsProfileGuids {
    <# Lower-cased GUIDs WT currently has in settings.json profiles.list --
       i.e. the profiles WT has actually materialized. Used by the convergent
       generatedProfiles invariant in Sync-TerminalState. Returns @() when
       settings.json is absent or unparseable. #>
    $settingsPath = Join-Path $env:LOCALAPPDATA 'Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState\settings.json'
    if (-not (Test-Path $settingsPath)) { return @() }
    try {
        $j = Get-Content $settingsPath -Raw | ConvertFrom-Json
        if ($j.profiles -and $j.profiles.list) {
            return @($j.profiles.list |
                Where-Object { $_.PSObject.Properties['guid'] } |
                ForEach-Object { $_.guid.ToLower() })
        }
    } catch { }
    return @()
}

function Clean-TerminalSettingsJson {
    <# Remove stale profiles and schemes from WT settings.json.

       Removes AgentWorktrees-sourced profiles whose GUID is stale (no longer
       in the current fragment) or changed (same GUID, updated content --
       must be rediscovered from the new fragment). #>
    param(
        [string[]]$StaleGuids = @(),
        [string[]]$NewFragmentGuids = @()
    )

    $settingsPath = Join-Path $env:LOCALAPPDATA 'Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState\settings.json'
    if (-not (Test-Path $settingsPath)) { return }

    try {
        $raw = Get-Content $settingsPath -Raw -ErrorAction Stop
        $json = $raw | ConvertFrom-Json -ErrorAction Stop
    } catch {
        Write-ServiceWarn "Could not parse WT settings.json for cleanup: $_"
        return
    }

    # If no GUIDs were passed, read them from the fragment on disk
    if ($NewFragmentGuids.Count -eq 0) {
        $fragmentPath = Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\AgentWorktrees\agent-worktrees.json'
        if (Test-Path $fragmentPath) {
            try {
                $frag = Get-Content $fragmentPath -Raw | ConvertFrom-Json
                $NewFragmentGuids = @($frag.profiles | ForEach-Object { $_.guid.ToLower() })
            } catch { }
        }
    }

    $changed = $false

    if ($json.profiles -and $json.profiles.list) {
        $before = $json.profiles.list.Count
        $json.profiles.list = @($json.profiles.list | Where-Object {
            if (-not $_.PSObject.Properties['source']) {
                # Manually-added (no source) -- keep unless GUID is explicitly stale
                if ($_.PSObject.Properties['guid'] -and $_.guid.ToLower() -in $StaleGuids) {
                    return $false
                }
                return $true
            }

            # AgentWorktrees-sourced: remove if stale or not in current fragment
            if ($_.source -eq 'AgentWorktrees') {
                if ($_.PSObject.Properties['guid']) {
                    $g = $_.guid.ToLower()
                    # Remove if stale/changed, or if not in current fragment at all
                    if ($g -in $StaleGuids) { return $false }
                    return ($g -in $NewFragmentGuids)
                }
                return $false  # no GUID = orphan, remove
            }

            return $true
        })
        $removed = $before - $json.profiles.list.Count
        if ($removed -gt 0) {
            $changed = $true
            Write-ServiceChanged "Removed $removed stale profile(s) from WT settings.json"
        }
    }

    if ($changed) {
        $backup = "$settingsPath.wt-backup-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
        Copy-Item $settingsPath $backup -Force
        $json | ConvertTo-Json -Depth 20 | Set-Content $settingsPath -Encoding UTF8
        Write-ServiceOk "WT settings.json cleaned (backup: $backup)"
    }
}

function Deploy-WslBinstub {
    <# Deploy a thin project binstub into WSL's ~/.local/bin/.
       The binstub launches via the agent-worktrees Python CLI if installed,
       or prints setup instructions if not.  Returns $true if deployed,
       $false if WSL is unavailable or deployment failed. #>

    if (-not (Test-WslAvailable)) { return $false }

    # Detect default distro (already validated by Test-WslAvailable)
    $distro = Get-WslDefaultDistro
    if (-not $distro) {
        Write-ServiceWarn "No WSL distro found - skipping binstub"
        return $false
    }

    # Generate thin launcher with helpful error when not yet installed. Routes
    # through the WSL-side `agent-worktrees` tool binstub (deployed by its own
    # install.sh's deploy_tool_binstub at $HOME/.local/bin/agent-worktrees) via
    # `--project`, exactly like every other modern project binstub -- NOT the
    # shared launch-session.sh script, which was retired from agent-worktrees
    # in the phase-3b relocation (worktree-manager-control-plane/phase-3b-mux-
    # relocation.md) and hasn't been deployed at its old install path since.
    $binstubScript = @"
#!/usr/bin/env bash
# agent-worktrees project binstub
# Thin binstub for $ProjectName - deployed by agent-worktrees (Windows)
# Requires agent-worktrees to be installed in WSL via the copilot-extensions plugin.
_launcher="`$HOME/.local/bin/agent-worktrees"
if [[ -x "`$_launcher" ]]; then
    exec "`$_launcher" --project "$ProjectName" "`$@"
else
    echo "agent-worktrees is not installed in WSL." >&2
    echo "To set up:" >&2
    echo "  1. Install the copilot-extensions plugin in WSL" >&2
    echo "  2. Run: agent-worktrees install --project-name $ProjectName" >&2
    exit 1
fi
"@

    # Deploy to WSL via base64 to avoid quoting issues
    try {
        $r = Invoke-WslWithTimeout -Arguments @('-d', $distro, '--', 'bash', '-c', 'mkdir -p "$HOME/.local/bin"') -TimeoutSeconds 10
        if ($r.TimedOut) {
            Write-ServiceWarn "WSL mkdir timed out - skipping binstub"
            return $false
        }

        $cleanScript = $binstubScript -replace "`r", ""
        $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($cleanScript))
        $deployCmd = "echo `"$b64`" | base64 -d > `"`$HOME/.local/bin/$ProjectName`" && chmod +x `"`$HOME/.local/bin/$ProjectName`""
        $r = Invoke-WslWithTimeout -Arguments @('-d', $distro, '--', 'bash', '-c', $deployCmd) -TimeoutSeconds 10

        if ($r.TimedOut) {
            Write-ServiceWarn "WSL binstub deploy timed out"
            return $false
        }
        if ($r.Success) {
            Write-ServiceOk "WSL binstub deployed to ~/.local/bin/$ProjectName ($distro)"

            # Record distro in projects registry (metadata only, not used for
            # gating) through the single Python registry writer.
            Register-ProjectEntry -ExtraArgs @('--wsl-state', 'bootstrap', '--wsl-distro', $distro)

            return $true
        } else {
            Write-ServiceWarn "Failed to deploy WSL binstub"
            return $false
        }
    } catch {
        Write-ServiceWarn "Failed to deploy WSL binstub: $_"
        return $false
    }
}

function Test-WorktreeManagerVersionAtLeast {
    <# Compare a captured ``--version`` output string against a minimum
       (major, minor, patch, dev) tuple -- mirrors agent_worktrees' own
       Python ``_probe_worktree_manager_version``/``_WORKTREE_MANAGER_MIN_
       PICKER_VERSION`` comparison so both sides of the health-check use the
       same semantics (a release build, with no ``-devN`` suffix, always
       compares as newer than any dev build of the same major.minor.patch). #>
    param([string]$VersionText, [int[]]$Minimum)
    if ($VersionText -notmatch '(\d+)\.(\d+)\.(\d+)(?:-dev(\d+))?') { return $false }
    $dev = if ($Matches[4]) { [int]$Matches[4] } else { 1000000 }
    $parts = @([int]$Matches[1], [int]$Matches[2], [int]$Matches[3], $dev)
    for ($i = 0; $i -lt 4; $i++) {
        if ($parts[$i] -gt $Minimum[$i]) { return $true }
        if ($parts[$i] -lt $Minimum[$i]) { return $false }
    }
    return $true
}

# The lowest worktree-manager version that has terminal-fragment --deploy /
# profiles apply --mirror (Phase 3e Step 5a, 0.1.0-dev75).
$script:WorktreeManagerDeployMinVersion = @(0, 1, 0, 75)

function Get-UsableWorktreeManagerBin {
    <# Resolve the Worktree Manager binstub on PATH, but only if it is
       actually invocable AND new enough to support the deploy mechanism
       (mirrors agent_worktrees' own Python ``_usable_worktree_manager()``
       PATH + ``--version`` health-check + minimum-version guard) -- a
       stale, broken, or too-old binstub falls back to the local
       implementation instead of silently failing or erroring on an
       unrecognized flag. #>
    $cmd = Get-Command worktree-manager -ErrorAction SilentlyContinue
    if (-not $cmd) { return $null }
    try {
        $verOut = & $cmd.Source --version 2>&1
    } catch {
        return $null
    }
    if ($LASTEXITCODE -ne 0) { return $null }
    if (-not (Test-WorktreeManagerVersionAtLeast -VersionText ($verOut -join ' ') -Minimum $script:WorktreeManagerDeployMinVersion)) {
        return $null
    }
    return $cmd.Source
}

function Deploy-Shortcuts {
    <# Compatibility entry point; Manager owns profile and shortcut reconciliation. #>
    param([string]$Machine)

    if ($env:AGENT_WORKTREES_DEFER_LOCAL_INTEGRATION -eq '1') { return $true }
    $manager = Get-UsableWorktreeManagerBin
    if (-not $manager) {
        Write-ServiceWarn 'Worktree Manager is required to reconcile profiles and shortcuts.'
        return $false
    }
    $managerArgs = @('refresh-profiles')
    if ($ProjectName) { $managerArgs += $ProjectName }
    $managerArgs += @('--machine', $Machine)
    $profileJson = & $manager @managerArgs
    $profileExit = $LASTEXITCODE
    try {
        $profileResult = ($profileJson -join "`n") | ConvertFrom-Json -ErrorAction Stop
    } catch {
        Write-ServiceWarn "Profile refresh returned an invalid result; update Worktree Manager: $_"
        return $false
    }
    if ($profileResult -isnot [PSCustomObject] -or
        -not $profileResult.PSObject.Properties['schema'] -or
        $profileResult.schema -ne 'copilot-extensions.terminal-profile-refresh' -or
        -not $profileResult.PSObject.Properties['version'] -or $profileResult.version -ne 1 -or
        -not $profileResult.PSObject.Properties['status']) {
        Write-ServiceWarn 'Profile refresh protocol is unavailable; update Worktree Manager.'
        return $false
    }
    if ($profileExit -ne 0 -or $profileResult.status -ne 'verified_current') {
        $detail = if ($profileResult.PSObject.Properties['error']) { $profileResult.error } else { "exit $profileExit" }
        Write-ServiceWarn "Profile refresh did not verify current local integration: $detail"
        return $false
    }
    Write-ServiceOk 'Windows Terminal profiles and shortcuts reconciled via Worktree Manager'
    return $true
}

function Deploy-CopilotPlugin {
    <# Install agent-worktrees from the copilot-extensions marketplace.
       Ensures the marketplace is registered, installs or updates the plugin,
       then removes any stale _direct install.

       When the installer itself is running from the installed-plugins
       directory (i.e. invoked by cmd_update after it already ran
       'copilot plugin update'), skip the update call to avoid EBUSY
       errors from trying to replace files in our own working directory. #>

    try {
        $copilotCommand = @(Resolve-CopilotCommand)
    } catch {
        Write-ServiceErr $_.Exception.Message
        throw
    }
    if ($copilotCommand.Count -eq 0) {
        Write-ServiceWarn "Copilot CLI not found - skipping plugin install"
        return
    }
    $copilotExecutable = $copilotCommand[0]
    $copilotPrefix = @()
    if ($copilotCommand.Count -gt 1) {
        $copilotPrefix = @($copilotCommand[1..($copilotCommand.Count - 1)])
    }

    # Self-staging changes PluginDir, not the original payload's source kind.
    $runningFromInstalled = (Get-SourceKind -PluginPath $PluginDir.Path) -eq 'marketplace'

    # 1. Register marketplace if not present
    $marketplaces = Invoke-NativeCapture { & $copilotExecutable @copilotPrefix plugin marketplace list }
    if ($marketplaces.ExitCode -ne 0) {
        Write-ServiceWarn "Failed to inspect marketplaces: $($marketplaces.Output)"
        return
    }
    if ($marketplaces.Output -notmatch 'copilot-extensions') {
        $addOut = Invoke-NativeCapture { & $copilotExecutable @copilotPrefix plugin marketplace add ThomasMichon/copilot-extensions }
        if ($addOut.ExitCode -ne 0) {
            Write-ServiceWarn "Failed to register marketplace: $($addOut.Output)"
            return
        }
        Write-ServiceChanged "Registered copilot-extensions marketplace"
    }

    # 2. Parse current plugin state
    $pluginList = Invoke-NativeCapture { & $copilotExecutable @copilotPrefix plugin list }
    if ($pluginList.ExitCode -ne 0) {
        Write-ServiceWarn "Failed to inspect plugins: $($pluginList.Output)"
        return
    }
    $hasMarketplace = $false
    $hasDirect = $false
    foreach ($line in ($pluginList.Output -split '\r?\n')) {
        if ($line -match 'agent-worktrees@copilot-extensions') {
            $hasMarketplace = $true
        } elseif ($line -match 'agent-worktrees' -and $line -notmatch '@') {
            $hasDirect = $true
        }
    }

    # 3. Install or update marketplace plugin
    if ($runningFromInstalled) {
        Write-ServiceOk "Copilot plugin updated (marketplace)"
    } elseif ($hasMarketplace) {
        $out = Invoke-NativeCapture { & $copilotExecutable @copilotPrefix plugin update agent-worktrees@copilot-extensions }
        if ($out.ExitCode -ne 0) {
            Write-ServiceWarn "Plugin update failed: $($out.Output)"
        } else {
            Write-ServiceOk "Copilot plugin updated (marketplace)"
        }
    } else {
        $copilotCommandJson = ConvertTo-Json -Compress -InputObject @($copilotCommand)
        $out = Invoke-NativeCapture {
            & $VenvPython -m agent_worktrees.activation_preservation `
                agent-worktrees@copilot-extensions `
                --copilot-command-json $copilotCommandJson
        }
        if ($out.ExitCode -ne 0) {
            Write-ServiceWarn "Plugin install failed: $($out.Output)"
            return
        }
        Write-ServiceChanged "Copilot plugin installed (agent-worktrees@copilot-extensions)"
    }

    # 4. Remove stale _direct install if marketplace is now present
    if ($hasDirect) {
        $verify = Invoke-NativeCapture { & $copilotExecutable @copilotPrefix plugin list }
        if ($verify.ExitCode -eq 0 -and $verify.Output -match 'agent-worktrees@copilot-extensions') {
            $removed = Invoke-NativeCapture { & $copilotExecutable @copilotPrefix plugin uninstall agent-worktrees }
            if ($removed.ExitCode -eq 0) {
                Write-ServiceChanged "Removed stale _direct plugin install"
            } else {
                Write-ServiceWarn "Failed to remove stale _direct plugin install: $($removed.Output)"
            }
        }
    }
}

function Ensure-CopilotExperimental {
    <# Ensure experimental: true in Copilot CLI settings.json.
       The CLI gates extension loading on this flag -- COPILOT_FEATURE_FLAGS
       alone is not sufficient. Both are required. #>
    $settingsFile = Join-Path $env:USERPROFILE '.copilot\settings.json'
    if (-not (Test-Path $settingsFile)) { return }

    try {
        $raw = Get-Content $settingsFile -Raw
        $settings = $raw | ConvertFrom-Json
    } catch {
        Write-ServiceWarn "Could not parse $settingsFile -- skipping"
        return
    }

    $experimental = $settings.PSObject.Properties['experimental']
    if ($experimental -and $experimental.Value -eq $true) {
        Write-ServiceOk "Copilot experimental mode enabled"
        return
    }

    if ($experimental) {
        $settings.experimental = $true
    } else {
        $settings | Add-Member -NotePropertyName experimental -NotePropertyValue $true
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText(
        $settingsFile,
        ($settings | ConvertTo-Json -Depth 10),
        $utf8NoBom
    )
    Write-ServiceChanged "Copilot experimental mode enabled (required for extensions)"
}

function Deploy-GitHooksPath {
    <# Point core.hooksPath at tools/hooks ONLY for repos that actually ship a
       tools/hooks dir (the legacy scheme). Repos using the PR-workflow hook
       multi-machine system keep the DEFAULT .git/hooks (where install_hooks writes the
       shims) -- pointing hooksPath at a missing tools/hooks silently disables
       them (dotfiles#234). Also self-heal a stale pointer an older installer
       left behind when the repo no longer ships tools/hooks. #>
    if (-not $RepoDir) { return }
    $current = git --no-pager -C $RepoDir config --local core.hooksPath 2>$null
    $hasToolsHooks = (Test-Path (Join-Path $RepoDir 'tools\hooks\pre-commit')) -or `
                     (Test-Path (Join-Path $RepoDir 'tools\hooks\pre-push'))
    if (-not $hasToolsHooks) {
        if ($current -eq 'tools/hooks') {
            git -C $RepoDir config --local --unset core.hooksPath 2>$null
            Write-ServiceChanged "Cleared stale core.hooksPath (repo ships no tools/hooks; PR-workflow shims use .git/hooks)"
        }
        return
    }
    if ($current -eq 'tools/hooks') {
        Write-ServiceOk "Git hooksPath = tools/hooks"
        return
    }
    if ($current -and $current -ne 'tools/hooks') {
        Write-ServiceWarn "Git core.hooksPath already set to '$current' - not overwriting"
        Write-Host "    To update manually: git -C $RepoDir config --local core.hooksPath tools/hooks"
        return
    }
    git -C $RepoDir config --local core.hooksPath tools/hooks
    Write-ServiceChanged "Set git core.hooksPath = tools/hooks"
}

function Test-PathIncludes {
    param([string]$Dir)
    $pathDirs = $env:PATH -split ';'
    return ($pathDirs -contains $Dir)
}

function Assert-PathIncludes {
    param([string]$Dir)
    if (-not (Test-PathIncludes $Dir)) {
        Write-ServiceErr "$Dir is not on PATH"
        Write-Host "    Add it: [Environment]::SetEnvironmentVariable('PATH', `$env:PATH + ';$Dir', 'User')"
    } else {
        Write-ServiceOk "$Dir is on PATH"
    }
}

function Remove-Binstub {
    if ($HasProject -and (Test-Path $VenvPython)) {
        $savedPayloadRoot = $env:AGENT_WORKTREES_PAYLOAD_ROOT
        try {
            $env:AGENT_WORKTREES_PAYLOAD_ROOT = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
                $env:COPILOT_PLUGIN_STAGED_FROM
            } else {
                $PluginDir
            }
            & $invokeAdmissionPython -Candidate $VenvPython -Arguments @(
                '-m', 'agent_worktrees', 'reconcile-binstubs', '--remove', $ProjectName) -StreamOutput
            if ($LASTEXITCODE -ne 0) {
                Write-ServiceWarn 'Project binstub preserved (ownership check failed)'
            }
        } finally {
            if ($null -eq $savedPayloadRoot) {
                Remove-Item Env:AGENT_WORKTREES_PAYLOAD_ROOT -ErrorAction SilentlyContinue
            } else {
                $env:AGENT_WORKTREES_PAYLOAD_ROOT = $savedPayloadRoot
            }
        }
    }
    foreach ($stub in @('mark-session-complete.cmd', 'mark-session-complete.ps1', 'agent-worktrees.cmd', 'agent-worktrees.ps1')) {
        $path = Join-Path $LocalBin $stub
        if (Test-Path $path) {
            Remove-Item $path -Force
            Write-ServiceChanged "Removed binstub: $path"
        }
    }
    foreach ($stub in @('agent-worktrees-update-entry.sh', 'agent-worktrees-update-entry.ps1', 'agent-worktrees-update-json.awk')) {
        $path = Join-Path $LocalBin $stub
        $source = Join-Path $PluginDir "bin\$stub"
        if ($stub -eq 'agent-worktrees-update-json.awk') {
            $source = Join-Path $ScriptDir 'installation-context\json-query.awk'
        }
        if ((Test-Path -LiteralPath $path -PathType Leaf) -and
            -not ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) {
            $actual = [IO.File]::ReadAllText($path).Replace("`r`n", "`n")
            $expected = [IO.File]::ReadAllText($source).Replace("`r`n", "`n")
            if ($actual -ceq $expected) {
                Remove-Item -LiteralPath $path
                Write-ServiceChanged "Removed owned update helper: $path"
            }
        }
    }
}

function Remove-LegacyBinstubs {
    # Sweep legacy alias binstubs from both BinDir and LocalBin, covering
    # bare (bash), .cmd (Windows) and .ps1 variants.
    $removed = 0
    foreach ($name in $LegacyBinstubs) {
        foreach ($dir in @($BinDir, $LocalBin)) {
            foreach ($variant in @($name, "$name.cmd", "$name.ps1")) {
                $path = Join-Path $dir $variant
                if (Test-Path $path) {
                    Remove-Item $path -Force -ErrorAction SilentlyContinue
                    $removed++
                }
            }
        }
    }
    if ($removed -gt 0) {
        Write-ServiceChanged "Removed $removed legacy binstub(s)"
    }
}

function Reconcile-Binstubs {
    <# Reconcile project binstubs in ~/.local/bin against projects.yaml:
       deploy a complete set (.ps1 + .cmd) for every registered project and
       remove signature-matched stubs for deregistered ones. Delegates to the
       Python implementation (single, cross-platform source of truth) so it runs
       regardless of whether this install has a project context. #>
    if ($env:AGENT_WORKTREES_DEFER_LOCAL_INTEGRATION -eq '1') { return }
    if (-not (Test-Path $VenvPython)) { return }
    $savedPayloadRoot = $env:AGENT_WORKTREES_PAYLOAD_ROOT
    try {
        $env:PYTHONUTF8 = '1'
        $env:AGENT_WORKTREES_PAYLOAD_ROOT = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
            $env:COPILOT_PLUGIN_STAGED_FROM
        } else {
            $PluginDir
        }
        & $VenvPython -m agent_worktrees reconcile-binstubs 2>&1 |
            ForEach-Object { Write-Host "  $_" }
    } catch {
        Write-ServiceWarn "Binstub reconciliation skipped: $_"
    } finally {
        if ($null -eq $savedPayloadRoot) {
            Remove-Item Env:AGENT_WORKTREES_PAYLOAD_ROOT -ErrorAction SilentlyContinue
        } else {
            $env:AGENT_WORKTREES_PAYLOAD_ROOT = $savedPayloadRoot
        }
    }
}

# -- Actions --------------------------------------------------------------

function Copy-StampDirectory {
    param([string]$Source, [string]$Destination)
    if ([IO.File]::GetAttributes($Source) -band [IO.FileAttributes]::ReparsePoint) {
        throw "Snapshot source directory is a reparse point: $Source"
    }
    [void][IO.Directory]::CreateDirectory($Destination)
    foreach ($file in [IO.Directory]::EnumerateFiles($Source)) {
        [IO.File]::Copy($file, [IO.Path]::Combine($Destination, [IO.Path]::GetFileName($file)), $true)
    }
    foreach ($directory in [IO.Directory]::EnumerateDirectories($Source)) {
        if ([IO.Path]::GetFileName($directory) -eq '__pycache__') { continue }
        Copy-StampDirectory $directory ([IO.Path]::Combine($Destination, [IO.Path]::GetFileName($directory)))
    }
}

function Invoke-Stamp {
    # Fast base install (#1393, snapshot slot model): copy the payload SOURCE into
    # ~/.agent-worktrees/snapshots/<ver>/, record markers, and deploy ONLY the
    # self-provisioning GLOBAL `agent-worktrees` tool binstub -- deferring the venv
    # build (and the full launcher install: wrappers, hooks, guards, terminal,
    # copilot plugin, per-project binstubs) to a LEAN `provision` on first use. No
    # venv, no uv; never holds the marketplace payload open (copies from the
    # already self-staged $PluginDir). Mirrors the POSIX install.sh `stamp`.
    Write-Step 'agent-worktrees stamp; runtime deferred to first use'
    if (-not $SrcVersion) { Write-ServiceErr 'Cannot stamp: no version in pyproject.toml'; exit 1 }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($dir in @($InstallDir, $LocalBin)) { Ensure-InstallDir $dir }
    Assert-SourceRuntime
    $snapDir = Join-Path (Join-Path $InstallDir 'snapshots') $SrcVersion
    if ($SourceRuntimeIdentity) {
        $snapDir = Publish-SourceSnapshot
    } elseif (-not (Test-Path $snapDir)) {
        $snapTmp = "$snapDir.tmp-$PID"
        if (Test-Path $snapTmp) { Remove-Item $snapTmp -Recurse -Force -ErrorAction SilentlyContinue }
        New-Item -ItemType Directory -Path $snapTmp -Force | Out-Null
        $exclude = @('.git', '__pycache__', '.venv', 'node_modules', 'build', 'dist', '.pytest_cache', '.mypy_cache', 'tests')
        Get-ChildItem -LiteralPath $PluginDir -Force | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
            $destination = [IO.Path]::Combine($snapTmp, $_.Name)
            if ($_.PSIsContainer) {
                Copy-StampDirectory $_.FullName $destination
            } else {
                [IO.File]::Copy($_.FullName, $destination, $true)
            }
        }
        Move-Item -LiteralPath $snapTmp -Destination $snapDir
        Write-ServiceOk "Snapshot: $snapDir"
    } else {
        Write-ServiceSkipped "Snapshot already stamped: $snapDir"
    }
    Assert-SourceRuntime
    if ($SourceRuntimeIdentity) { Assert-SourceRuntime -Payload $snapDir }
    if ($SourceRuntimeIdentity) {
        Publish-SourceRedirects -Snapshot $snapDir
    } else {
        [System.IO.File]::WriteAllText((Join-Path $InstallDir 'payload-dir'), "$snapDir", $utf8NoBom)
        [System.IO.File]::WriteAllText((Join-Path $InstallDir 'stamped-version'), $SrcVersion, $utf8NoBom)
    }
    Deploy-GlobalBinstub
    Write-ServiceOk 'Stamped: agent-worktrees tool binstub on PATH; runtime provisions on first use.'
}

if ($Action -ne 'uninstall') {
    Initialize-SourceRuntime
    Assert-SourceRuntime
}

if (-not $ContextualInstall -and $Action -in @('install', 'update', 'provision', 'stamp', 'uninstall', 'repair', 'dev', 'dev-release', 'publish-runtime-helpers')) {
    & $invokeAdmissionPython -Candidate $admissionPython -StreamOutput -Arguments (
        $admissionArgs + @('--check-lifecycle', '--lifecycle-operation', $admissionOperation))
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

try {
if ($Action -in @('install', 'update', 'provision')) {
    . (Join-Path $PSScriptRoot 'installer-instance-reconcile.ps1')
    Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir
}
switch ($Action) {
    'publish-runtime-helpers' {
        if (-not $RuntimePublicationPlan -or -not $RuntimePublicationDigest -or -not $BootstrapPython) {
            throw 'Helper publication requires its admitted plan, digest and base interpreter.'
        }
        $nativeCallback = Join-Path $NativeScriptRoot 'runtime_install.py'
        $nativeError = ''
        $arguments = @('-I', '-B', '-X', 'utf8', $nativeCallback,
            '--root', $InstallDir, '--plugin', $PluginDir.ToString(),
            '--inspect-helper-publication', $RuntimePublicationPlan,
            '--publication-digest', $RuntimePublicationDigest)
        $document = Invoke-Hidden -FilePath $BootstrapPython -ArgList $arguments -ErrorOutput ([ref]$nativeError)
        if ($LASTEXITCODE -ne 0) { throw "Helper publication admission failed: $document$nativeError" }
        $publication = $document | ConvertFrom-Json
        $PluginDir = [string]$publication.content
        $ScriptDir = Join-Path $PluginDir 'scripts'
        $script:VenvPython = [string]$publication.python
        $script:RuntimePublicationCopies = [string]$publication.copies
        if ($publication.scope -eq 'wrappers') {
            if (-not (Deploy-Wrappers)) { throw 'Required wrappers were not published.' }
        } elseif ($publication.scope -eq 'resolvers') {
            if (-not (Deploy-RuntimeResolvers)) { throw 'Required resolvers were not published.' }
        } else { throw 'Invalid helper publication scope.' }
        if (-not $ContextualInstall) {
            if (-not (Test-Path -LiteralPath (Join-Path $ScriptDir 'installation-context\json-query.awk') -PathType Leaf)) {
                throw 'Update source reader is missing.'
            }
            foreach ($stub in @('agent-worktrees-update-entry.sh', 'agent-worktrees-update-entry.ps1', 'agent-worktrees', 'agent-worktrees.ps1', 'agent-worktrees.cmd')) {
                if (-not (Test-Path -LiteralPath (Join-Path $PluginDir "bin\$stub") -PathType Leaf)) {
                    throw "Required global binstub is missing: $stub"
                }
            }
            Deploy-GlobalBinstub
        }
        $arguments = @('-I', '-B', '-X', 'utf8', $nativeCallback,
            '--root', $InstallDir, '--plugin', $PluginDir.ToString(),
            '--complete-helper-publication', $RuntimePublicationPlan,
            '--publication-digest', $RuntimePublicationDigest)
        [void](Invoke-Hidden -FilePath $BootstrapPython -ArgList $arguments -ErrorOutput ([ref]$nativeError))
        if ($LASTEXITCODE -ne 0) { throw "Helper publication acknowledgement failed: $nativeError" }
    }
    'dev' {
        Write-Step 'agent-worktrees dev; explicitly claimed runtime'
        Deploy-PythonRuntime
        Write-V3Manifest
    }
    'dev-release' {
        Write-Step 'agent-worktrees dev-release; restore before releasing claim'
        Deploy-PythonRuntime
        Write-V3Manifest
    }
    'repair' {
        Write-Step 'agent-worktrees repair; distinct runtime generation'
        Deploy-PythonRuntime
        Write-V3Manifest
    }
    'stamp' {
        Invoke-Stamp
    }
    'provision' {
        # Lean runtime build (#1393): venv + package + activate + the global tool
        # binstub + manifest. Deliberately NOT the wrappers/hooks/guards/terminal/
        # copilot-plugin/per-project binstubs -- those belong to the full launcher
        # `install`. Invoked by the self-provisioning binstub on first use. Mirrors
        # the POSIX install.sh `provision`.
        Write-Step 'agent-worktrees provision; tools only, no launcher/hooks'
        try { git --version 2>&1 | Out-Null } catch {
            Write-ServiceErr 'Missing prerequisite: git'
            exit 1
        }
        foreach ($dir in @($InstallDir, $BinDir, $LocalBin)) { Ensure-InstallDir $dir }
        Deploy-PythonRuntime
        Deploy-GlobalBinstub
        Write-V3Manifest
        Write-ServiceOk "Runtime provisioned (marker -> versions/$SrcVersion); agent-worktrees tools ready."
    }
    'install' {
        Write-Step 'agent-worktrees install'

        $machine = Resolve-Machine
        Write-Host "  Machine: $machine"
        if ($HasProject) {
            Write-Host "  Project: $ProjectName"
            if ($RepoDir) { Write-Host "  Repo:    $RepoDir" }
        } else {
            Write-Host "  Project: (none - runtime only; pass -ProjectName to adopt a repo)"
        }

        # Prereq checks
        $missingPrereqs = @()
        try { git --version 2>&1 | Out-Null } catch { $missingPrereqs += 'git' }
        if ($missingPrereqs.Count -gt 0) {
            Write-ServiceErr "Missing prerequisites: $($missingPrereqs -join ', ')"
            exit 1
        }

        # Optional: psmux terminal multiplexer for session persistence. New
        # installs use 3.4.0; live legacy providers are never replaced here.
        # See Ensure-Psmux (shared with 'update' so existing boxes self-heal).
        if (-not $ContextualInstall) {
            Ensure-Psmux
        }

        # Structured contexts may mutate only their installation-local paths.
        $runtimeDirs = if ($ContextualInstall) {
            @($InstallDir, $BinDir)
        } else {
            @($InstallDir, $BinDir, $LocalBin)
        }
        if ($HasProject -and -not $ContextualInstall) {
            $runtimeDirs += @($ProjectDir, $WorktreesDir)
        }
        foreach ($dir in $runtimeDirs) {
            Ensure-InstallDir $dir
        }

        # -- Shared runtime (venv first: package install targets the venv) --
        Deploy-PythonRuntime
        if ($ContextualInstall) {
            Write-V3Manifest
            Write-ServiceOk "Context runtime installed at $InstallDir"
            exit 0
        }
        Write-V3Manifest
        if (-not ($InstallSource -or $WheelProfile)) { Deploy-CopilotPlugin }
        Deploy-GlobalBinstub
        if (-not ($InstallSource -or $WheelProfile)) { Ensure-CopilotExperimental }
        Assert-PathIncludes $LocalBin
        Remove-LegacyBinstubs
        Reconcile-Binstubs
        # Machine-wide terminal integration: deploy the per-session psmux
        # options + opt-in keybind scripts. We do NOT own ~/.psmux.conf -- the
        # launcher stamps the status bar + behaviors per-session at runtime.
        # Deploy regardless of project context (a project-less update must still
        # refresh the terminal scripts).
        Deploy-TerminalScripts

        # -- Project-specific (only when adopting) --
        if ($HasProject) {
            Deploy-Config -Machine $machine | Out-Null
            Register-ProjectEntry
            Reconcile-Binstubs
            [void](Deploy-Shortcuts -Machine $machine)
            if ($RepoDir) { Deploy-GitHooksPath }

            # Retire migrated managed instruction files (machine identity now via the session-machine hook)
            if ($RepoDir) {
                try {
                    $env:PYTHONUTF8 = '1'
                    & $VenvPython -m agent_worktrees --project $ProjectName deploy-instructions --machine $machine 2>&1 | ForEach-Object { Write-Host "  $_" }
                } catch {
                    Write-ServiceWarn "Instruction file deployment skipped: $_"
                }
            }
        }

        # Machine-local config schema migration (idempotent + atomic; never
        # touches repo-committed config -- that is an adopt concern). Stamps or
        # upgrades ~/.agent-worktrees/{config,repos,projects}.yaml. Non-fatal.
        try {
            $env:PYTHONUTF8 = '1'
            & $VenvPython -m agent_worktrees config-migrate 2>&1 | ForEach-Object { Write-Host "  $_" }
        } catch {
            Write-ServiceWarn "Config migration skipped: $_"
        }

        Write-Host ""
        Write-ServiceOk "Installation complete"
        Write-Host "  Runtime dir: $InstallDir"
        if ($HasProject) {
            Write-Host "  Project dir: $ProjectDir"
            Write-Host "  Usage:       $ProjectName"
        }
        Write-Host "  Runtime:     Python ($VenvPython)"
    }

    'uninstall' {
        Write-ServiceHeader "Uninstalling $ServiceName"
        if ($nativeDriverRequired) {
            Invoke-NativeRuntimeRemoval -Check
        } else {
            foreach ($name in @('windows-launch-broker.json', 'windows-launch-broker.pending.json')) {
                try {
                    [IO.File]::GetAttributes((Join-Path $InstallDir $name)) | Out-Null
                } catch [IO.FileNotFoundException] { continue
                } catch [IO.DirectoryNotFoundException] { continue }
                throw 'Contained uninstall cannot remove an adopted Windows runtime.'
            }
            & $invokeAdmissionPython -Candidate $admissionPython -Arguments (
                $uninstallArgs + @('--check', '--check-consumers')) -StreamOutput
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }

        if ($HasProject) {
            $projectPythonError = ''
            $projectPython = @(& $invokeAdmissionPython -Candidate $admissionPython -Arguments @(
                '-I', '-S', '-B', '-X', 'utf8', (Join-Path $ScriptDir 'uninstall-state.py'),
                '--project-python', $InstallDir, $ProjectName) -ErrorOutput ([ref]$projectPythonError))
            if ($projectPythonError) { [Console]::Error.Write($projectPythonError) }
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            $VenvPython = ($projectPython -join "`n") | ConvertFrom-Json -ErrorAction Stop
        }

        if ($HasProject -and $VenvPython -and (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
            $savedPayloadRoot = $env:AGENT_WORKTREES_PAYLOAD_ROOT
            try {
                $env:AGENT_WORKTREES_PAYLOAD_ROOT = if ($env:COPILOT_PLUGIN_STAGED_FROM) {
                    $env:COPILOT_PLUGIN_STAGED_FROM
                } else { $PluginDir }
                & $VenvPython -m agent_worktrees reconcile-binstubs --remove $ProjectName
                if ($LASTEXITCODE -ne 0) {
                    Write-ServiceWarn 'Project binstub preserved (ownership check failed)'
                }
            } finally { $env:AGENT_WORKTREES_PAYLOAD_ROOT = $savedPayloadRoot }
        }

        # Remove Windows Terminal fragment
        $fragDir = Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\AgentWorktrees'
        if ($RemoveConfig -and (Test-Path $fragDir)) {
            Remove-Item $fragDir -Recurse -Force
            Write-ServiceChanged "Removed Windows Terminal fragment: $fragDir"
        }

        $psmuxConf = Join-Path $env:USERPROFILE '.psmux.conf'
        if (Test-Path $psmuxConf) {
            Write-ServiceSkipped "Left ~/.psmux.conf in place (no longer managed by agent-worktrees)"
        }

        # Remove shortcuts
        $displayName = ($ProjectName -replace '-', ' ') -replace '(^| )(.)', { $_.Value.ToUpper() }
        if ($RemoveConfig) {
            foreach ($lnk in @("$displayName.lnk", "$displayName (WSL).lnk")) {
                $lnkPath = Join-Path $LocalBin $lnk
                if (Test-Path $lnkPath) { Remove-Item $lnkPath -Force }
            }
            Get-ChildItem -Path $LocalBin -Filter "$displayName (WSL: *).lnk" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
            Write-ServiceChanged "Removed shortcuts"
        }

        if ($nativeDriverRequired) {
            Invoke-NativeRuntimeRemoval
        } else {
            & $invokeAdmissionPython -Candidate $admissionPython -Arguments (
                $uninstallArgs + @('--remove-runtime')) -StreamOutput
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
        Write-ServiceChanged 'Removed finite owned runtime content'

        if ($RemoveConfig) {
            if (Test-Path $ProjectDir) {
                Remove-Item $ProjectDir -Recurse -Force
                Write-ServiceChanged "Removed project dir $ProjectDir (config + session metadata)"
            }
            if (Test-Path $InstallDir) {
                Remove-Item $InstallDir -Recurse -Force
                Write-ServiceChanged "Removed runtime dir $InstallDir"
            }
        } else {
            Write-ServiceSkipped "Config and session metadata preserved at $ProjectDir"
            Write-Host "    Use -RemoveConfig to delete everything"
        }

        Write-ServiceOk "Uninstall complete"
    }

    'start' {
        Write-ServiceHeader "Starting $ServiceName"
        Write-ServiceSkipped "Not a daemon - invoke with: $ProjectName"
    }

    'stop' {
        Write-ServiceHeader "Stopping $ServiceName"
        Write-ServiceSkipped "Not a daemon - Ctrl+C or close the terminal to end a session"
    }

    'status' {
        Write-ServiceHeader "$ServiceName Status"

        # Venv
        if (Test-Path $VenvPython) {
            Write-ServiceOk "Venv Python: $VenvPython"
        } else {
            Write-ServiceErr "Venv Python missing: $VenvPython"
        }

        # Package (installed in the venv)
        $prevEAP = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        & $VenvPython -c 'import agent_worktrees' 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-ServiceOk "Package importable in venv"
        } else {
            Write-ServiceErr "Package not importable in venv"
        }
        $ErrorActionPreference = $prevEAP

        # Interactive mux launch (relocated to Worktree Manager since Phase
        # 3b Sub-slice 2a Step 2; no in-plugin wrapper is deployed anymore).
        # A lightweight presence check only -- the real health-gated
        # resolution (version probe, current-version marker) lives in
        # cmd_launch's own `_usable_worktree_manager_launcher_dir`.
        $wmRoot = if ($env:WORKTREE_MANAGER_ROOT) { $env:WORKTREE_MANAGER_ROOT } else { Join-Path $env:USERPROFILE '.worktree-manager' }
        if (Test-Path (Join-Path $wmRoot 'current-version')) {
            Write-ServiceOk "Interactive launch: Worktree Manager found at $wmRoot"
        } else {
            Write-ServiceSkipped "Interactive launch: no Worktree Manager found; direct non-mux fallback"
        }

        # Binstub (.ps1 primary, .cmd fallback)
        $binstubPs1 = Join-Path $LocalBin "$ProjectName.ps1"
        $binstubCmd = Join-Path $LocalBin "$ProjectName.cmd"
        if (Test-Path $binstubPs1) {
            $sfx = if (Test-Path $binstubCmd) { ' (+ .cmd fallback)' } else { '' }
            Write-ServiceOk "Binstub installed at $binstubPs1$sfx"
        } elseif (Test-Path $binstubCmd) {
            Write-ServiceWarn "Only .cmd fallback at $binstubCmd (no .ps1 -- args may mangle in PowerShell)"
        } else {
            Write-ServiceErr "Binstub missing at $binstubPs1"
        }

        # Config (project dir)
        $configPath = Join-Path $ProjectDir 'config.yaml'
        if (Test-Path $configPath) {
            Write-ServiceOk "Config at $configPath"
        } else {
            Write-ServiceErr "Config missing at $configPath"
        }

        Assert-PathIncludes $LocalBin

        # Git hooks
        if ($RepoDir) {
            $hooksPath = git --no-pager -C $RepoDir config --local core.hooksPath 2>$null
        if ($hooksPath -eq 'tools/hooks') {
            Write-ServiceOk "Git hooksPath = tools/hooks"
        } elseif ($hooksPath) {
            Write-ServiceWarn "Git hooksPath = $hooksPath (expected tools/hooks)"
        } else {
            Write-ServiceErr "Git core.hooksPath not set - run 'update' to configure"
        }
        } else {
            Write-ServiceSkipped "Git hooks check skipped (no repo detected)"
        }

        # Windows Terminal fragment
        $fragmentPath = Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\AgentWorktrees\agent-worktrees.json'
        if (Test-Path $fragmentPath) {
            Write-ServiceOk "Windows Terminal fragment installed"
        } else {
            Write-ServiceErr "Windows Terminal fragment missing"
        }

        # Check for stale settings.json entries
        $wtSettingsPath = Join-Path $env:LOCALAPPDATA 'Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState\settings.json'
        if (Test-Path $wtSettingsPath) {
            try {
                $wtJson = Get-Content $wtSettingsPath -Raw | ConvertFrom-Json
                $fragPath = Join-Path $env:LOCALAPPDATA 'Microsoft\Windows Terminal\Fragments\AgentWorktrees\agent-worktrees.json'
                $fragGuids = @()
                if (Test-Path $fragPath) {
                    $frag = Get-Content $fragPath -Raw | ConvertFrom-Json
                    $fragGuids = @($frag.profiles | ForEach-Object { $_.guid.ToLower() })
                }
                $stale = @($wtJson.profiles.list | Where-Object {
                    $_.PSObject.Properties['source'] -and $_.source -eq 'AgentWorktrees' -and
                    $_.PSObject.Properties['guid'] -and $_.guid.ToLower() -notin $fragGuids
                })
                if ($stale.Count -gt 0) {
                    Write-ServiceWarn "WT settings.json has $($stale.Count) stale profile(s) - run 'update' to clean"
                } else {
                    Write-ServiceOk "WT settings.json clean"
                }
            } catch { }
        }

        # psmux-path.ps1 (the only terminal script agent-worktrees still
        # deploys itself; the per-session options/keybind scripts relocated
        # to Worktree Manager -- see the "Interactive launch" check above).
        $psmuxPathDeployed = Join-Path $BinDir 'psmux-path.ps1'
        if (Test-Path $psmuxPathDeployed) {
            Write-ServiceOk "terminal script at $BinDir (psmux-path.ps1)"
        } else {
            Write-ServiceWarn "psmux-path.ps1 missing - run 'update' to deploy"
        }

        # Active worktree sessions
        if (Test-Path $WorktreesDir) {
            $sessions = @(Get-ChildItem $WorktreesDir -Filter '*.yaml' -ErrorAction SilentlyContinue)
            $active = @($sessions | ForEach-Object {
                $content = Get-Content $_.FullName -Raw
                if ($content -match 'status:\s*active') { $_ }
            })
            Write-ServiceOk "$($active.Count) active worktree(s), $($sessions.Count) total"
        }

        # Deploy provenance
        Show-DeployStatus -InstallDir $InstallDir
    }

    'update-config' {
        Write-ServiceHeader "Updating $ServiceName Config"

        $configPath = Join-Path $ProjectDir 'config.yaml'
        if (-not (Test-Path $configPath)) {
            Write-ServiceErr "Config not found - run 'install' first"
            exit 1
        }

        if ($Force) {
            $machine = Resolve-Machine
            Deploy-Config -Machine $machine
        } else {
            Write-ServiceSkipped "Config is machine-generated - use -Force to regenerate"
            Write-Host "    Current: $configPath"
        }
    }

    'refresh-profiles' {
        # Narrow, fast mirror path (dotfiles#563): regenerate ONLY the Windows
        # Terminal fragment from the current terminal-profile selection. The
        # profile mirror used to invoke the full 'update' (venv redeploy, pip
        # install, binstub reconcile, psmux, instruction deploy -- ~60s+) under
        # the caller's 30s subprocess timeout, so it was killed before the
        # fragment (Deploy-Shortcuts) ever ran and the failure was swallowed.
        # This action runs only the fragment regen; a non-zero exit lets the
        # caller report mirror success honestly.
        if (-not (Test-Path $BinDir)) {
            Write-ServiceErr "Not installed - run 'install' first"
            exit 1
        }
        $refreshMachine = Resolve-Machine
        if ($HasProject) {
            $configPath = Join-Path $ProjectDir 'config.yaml'
            if (Test-Path $configPath) {
                try {
                    $cfgRaw = & $VenvPython -c "import yaml, json, sys; data = yaml.safe_load(open(sys.argv[1], encoding='utf-8')); print(json.dumps(data))" $configPath 2>$null
                    $cfgObj = $cfgRaw | ConvertFrom-Json
                    if ($cfgObj.machine) { $refreshMachine = $cfgObj.machine }
                } catch { }
            }
        }
        if (-not (Deploy-Shortcuts -Machine $refreshMachine)) { exit 1 }
    }

    'update' {
        Write-Step 'agent-worktrees update'

        if ($ContextualInstall) {
            foreach ($dir in @($InstallDir, $BinDir)) {
                Ensure-InstallDir $dir
            }
            Deploy-PythonRuntime
            Write-V3Manifest
            Write-ServiceOk "Context runtime updated at $InstallDir"
            exit 0
        }

        if ($ProvisionMissingRuntime) {
            try {
                git --version 2>&1 | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'Git prerequisite check failed.' }
            } catch {
                Write-ServiceErr 'Missing prerequisite: git'
                exit 1
            }
            $missingRuntimeBin = $false
            try {
                $binAttributes = [IO.File]::GetAttributes($BinDir)
                if (-not ($binAttributes -band [IO.FileAttributes]::Directory) -or
                    ($binAttributes -band [IO.FileAttributes]::ReparsePoint)) {
                    throw 'Runtime bin is not an ordinary directory.'
                }
            } catch [IO.FileNotFoundException] {
                $missingRuntimeBin = $true
            } catch [IO.DirectoryNotFoundException] {
                $missingRuntimeBin = $true
            }
            if ($missingRuntimeBin) {
                [void][IO.Directory]::CreateDirectory($BinDir)
                Write-ServiceChanged "Created $BinDir"
            }
        }
        if (-not (Test-Path $BinDir)) {
            Write-ServiceErr "Not installed - run 'install' first"
            exit 1
        }

        # -- Shared runtime (venv first: package install targets the venv) --
        Deploy-PythonRuntime
        if ($env:AGENT_WORKTREES_TARGETED_UPDATE -eq '1') {
            Deploy-GlobalBinstub
            Write-V3Manifest
            Write-ServiceOk "Targeted engine runtime update complete"
            exit 0
        }
        Deploy-CopilotPlugin
        Deploy-GlobalBinstub
        Ensure-CopilotExperimental
        Remove-LegacyBinstubs
        Reconcile-Binstubs
        # Machine-wide terminal integration (see install path): deploy the
        # per-session options + opt-in keybind scripts regardless of project
        # context.
        Ensure-Psmux
        Deploy-TerminalScripts

        # -- Project-specific (only when a project is known) --
        if ($HasProject) {
            Register-ProjectEntry
            Reconcile-Binstubs
            $updateMachine = Resolve-Machine
            $configPath = Join-Path $ProjectDir 'config.yaml'
            if (Test-Path $configPath) {
                try {
                    $cfgRaw = & $VenvPython -c "import yaml, json, sys; data = yaml.safe_load(open(sys.argv[1], encoding='utf-8')); print(json.dumps(data))" $configPath 2>$null
                    $cfgObj = $cfgRaw | ConvertFrom-Json
                    if ($cfgObj.machine) { $updateMachine = $cfgObj.machine }
                } catch { }
            }
            [void](Deploy-Shortcuts -Machine $updateMachine)
            if ($RepoDir) { Deploy-GitHooksPath }

            # Retire migrated managed instruction files (machine identity now via the session-machine hook)
            if ($RepoDir) {
                try {
                    $env:PYTHONUTF8 = '1'
                    & $VenvPython -m agent_worktrees --project $ProjectName deploy-instructions --machine $updateMachine 2>&1 | ForEach-Object { Write-Host "  $_" }
                } catch {
                    Write-ServiceWarn "Instruction file deployment skipped: $_"
                }
            }
        }

        # Machine-local config schema migration (idempotent + atomic; never
        # touches repo-committed config -- that is an adopt concern). Stamps or
        # upgrades ~/.agent-worktrees/{config,repos,projects}.yaml. Non-fatal.
        try {
            $env:PYTHONUTF8 = '1'
            & $VenvPython -m agent_worktrees config-migrate 2>&1 | ForEach-Object { Write-Host "  $_" }
        } catch {
            Write-ServiceWarn "Config migration skipped: $_"
        }

        Write-ServiceOk "Update complete"
    }
}

} finally {
    if (Test-Path -LiteralPath 'Function:\Stop-RuntimeConstruction') {
        Stop-RuntimeConstruction
    }
}

Complete-InstallerDiagnostics 0
