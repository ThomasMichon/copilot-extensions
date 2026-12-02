function Get-BridgeInstallerUvDirectory {
    $root = Get-Variable InstallDir -ValueOnly -ErrorAction SilentlyContinue
    if (-not $root) {
        $userHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
        $root = Join-Path $userHome '.agent-bridge'
    }
    return [IO.Path]::GetFullPath((Join-Path $root 'tool'))
}

function Find-BridgeInstallerUv {
    param([Parameter(Mandatory)][scriptblock]$InvokeCaptured)
    $executable = if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) { 'uv.exe' } else { 'uv' }
    $candidates = @(
        Get-Command uv -CommandType Application -All -ErrorAction SilentlyContinue |
            ForEach-Object { $_.Source }
        Join-Path (Get-BridgeInstallerUvDirectory) $executable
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

function Get-BridgeInstallerSupport {
    if ([IO.File]::ReadAllLines((Join-Path $PSScriptRoot 'install.sh')) -ccontains
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"') {
        return [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../../libs/installer-engine'))
    }
    return $PSScriptRoot
}

function Initialize-BridgeBootstrap {
    param(
        [ValidateSet('Inspect', 'Prepare')][string]$Operation = 'Inspect',
        [ValidateRange(1, 2147483647)][int]$TimeoutMilliseconds = 480000,
        [scriptblock]$InvokeSelected
    )
    $support = Get-BridgeInstallerSupport
    . (Join-Path $support 'bootstrap-uv.ps1')
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        . (Join-Path $support 'bootstrap-capture.ps1')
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
    $uv = Find-BridgeInstallerUv -InvokeCaptured $capture
    if (-not $uv) { throw 'Prepared uv 0.8.0 or newer is required; run explicit Bridge prerequisite setup.' }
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
    $script:BridgeInstallerSelection = $selection
    $env:PATH = (Split-Path -Parent $uv) + [IO.Path]::PathSeparator + $env:PATH
    if ($InvokeSelected) { & $InvokeSelected $selection $support $capture }
}
