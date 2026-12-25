param([switch]$PrepareUv)

function Get-SshInstallerUvDirectory {
    $directory = if ($env:UV_UNMANAGED_INSTALL) { $env:UV_UNMANAGED_INSTALL } elseif ($env:UV_INSTALL_DIR) {
        $env:UV_INSTALL_DIR
    } elseif ($env:XDG_BIN_HOME) { $env:XDG_BIN_HOME } elseif ($env:XDG_DATA_HOME) {
        Join-Path $env:XDG_DATA_HOME '../bin'
    } else {
        $userHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
        Join-Path $userHome '.local/bin'
    }
    return [IO.Path]::GetFullPath($directory)
}

function Find-SshInstallerUv {
    param([Parameter(Mandatory)][scriptblock]$InvokeCaptured)
    $executable = if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) { 'uv.exe' } else { 'uv' }
    $candidates = @(
        Get-Command uv -CommandType Application -All -ErrorAction SilentlyContinue |
            ForEach-Object { $_.Source }
        Join-Path (Get-SshInstallerUvDirectory) $executable
    )
    foreach ($candidate in $candidates) {
        if ($candidate -match '[\r\n]' -or $candidate -match '[\\/]WindowsApps[\\/]' -or
            -not [IO.File]::Exists($candidate)) { continue }
        $result = Invoke-UvBootstrapSelection -Uv $candidate -Arguments @('--version') `
            -InvokeCaptured $InvokeCaptured -IsolateSelection
        if ($result.ExitCode -eq 0 -and
            $result.Stdout -match '\Auv[ \t]+([0-9]+\.[0-9]+\.[0-9]+)(?:[ \t(+]|\r?\n|\z)' -and
            [version]$Matches[1] -ge [version]'0.8.0') {
            return $candidate
        }
    }
    return $null
}

function Get-SshInstallerSupport {
    if ([IO.File]::ReadAllLines((Join-Path $PSScriptRoot 'install.sh')) -ccontains
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"') {
        return [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../../libs/installer-engine'))
    }
    return $PSScriptRoot
}

function Initialize-SshBootstrap {
    param(
        [ValidateSet('Inspect', 'Prepare')][string]$Operation = 'Inspect',
        [ValidateRange(1, 2147483647)][int]$TimeoutMilliseconds = 480000
    )
    $support = Get-SshInstallerSupport
    . (Join-Path $support 'bootstrap-uv.ps1')
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $captureSupport = if (Test-Path -LiteralPath (Join-Path $support 'bootstrap-capture.ps1')) {
            $support
        } else {
            Join-Path $PSScriptRoot '_bootstrap_python'
        }
        . (Join-Path $captureSupport 'bootstrap-capture.ps1')
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $budget = if ($Operation -eq 'Prepare') { 480000 } else { 30000 }
    $budget = [Math]::Min($budget, $TimeoutMilliseconds)
    $capture = {
        param([string]$FilePath, [string[]]$ArgList, [hashtable]$Environment)
        $remaining = $budget - $clock.ElapsedMilliseconds
        if ($remaining -le 1) { throw [TimeoutException]::new('WATCHDOG: installer bootstrap deadline.') }
        $cleanup = [int][Math]::Min(3000, [Math]::Max(1, [Math]::Floor($remaining / 4)))
        if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
            return Invoke-BootstrapOwnedCapture -FilePath $FilePath -ArgList $ArgList `
                -Environment $Environment -TimeoutMilliseconds ([int]$remaining) -CleanupMilliseconds $cleanup
        }
        $diagnostic = ''
        $output = Invoke-Hidden -FilePath $FilePath -ArgList $ArgList -Environment $Environment `
            -InputText '' -ErrorOutput ([ref]$diagnostic) `
            -TimeoutMilliseconds ([int]$remaining) -CleanupMilliseconds $cleanup
        [pscustomobject]@{ ExitCode = $LASTEXITCODE; Stdout = [string]$output; Stderr = $diagnostic }
    }
    $uv = Find-SshInstallerUv -InvokeCaptured $capture
    if (-not $uv -and $Operation -eq 'Prepare') {
        $localBin = Get-SshInstallerUvDirectory
        $acquisitionEnvironment = Get-UvBootstrapEnvironment
        $acquisitionEnvironment.UV_INSTALL_DIR = $localBin
        $hostPath = (Get-Process -Id $PID).Path
        $result = & $capture -FilePath $hostPath -ArgList @(
            '-NoProfile', '-File', $PSCommandPath, '-PrepareUv'
        ) -Environment $acquisitionEnvironment
        if ($result.Stderr) { [Console]::Error.Write($result.Stderr) }
        if ($result.ExitCode -ne 0) { throw 'UV prerequisite setup failed; no Python fallback was attempted.' }
        $env:PATH = $localBin + [IO.Path]::PathSeparator + $env:PATH
        $uv = Find-SshInstallerUv -InvokeCaptured $capture
    }
    if (-not $uv) { throw 'Prepared uv 0.8.0 or newer is required; run explicit prerequisite setup.' }
    $selection = Resolve-UvBootstrapPython -RequestFile (
        Join-Path $support 'installer-instance-python-version.txt'
    ) -Operation $Operation -UvPath $uv -InvokeCaptured $capture -IsolateSelection
    if ($selection.Status -cne 'selected') {
        throw ('Managed installer Python is unavailable: ' + $selection.Reason)
    }
    $probe = & $capture -FilePath $selection.Python -ArgList @(
        '-I', '-S', '-B', '-c', 'import sys; sys.exit(sys.version_info < (3, 10))'
    ) -Environment (Get-UvBootstrapEnvironment)
    if ($probe.ExitCode -ne 0) { throw 'Managed installer Python does not satisfy the helper requirement.' }
    $script:SshInstallerSelection = $selection
    $env:PATH = (Split-Path -Parent $uv) + [IO.Path]::PathSeparator + $env:PATH
}

if ($PrepareUv) {
    $ErrorActionPreference = 'Stop'
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    } else {
        Invoke-RestMethod https://astral.sh/uv/install.sh | & sh
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    exit 0
}
