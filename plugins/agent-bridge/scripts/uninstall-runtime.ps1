function Get-FiniteUninstallPython {
    param([Parameter(Mandatory)][string]$InstallRoot)
    $InstallDir = $InstallRoot
    . (Join-Path $PSScriptRoot 'installer-bootstrap.ps1')
    if (-not (Get-Command Resolve-NativeBootstrapPython -CommandType Function -ErrorAction SilentlyContinue)) {
        . (Join-Path $PSScriptRoot 'versioned_runtime_native.ps1')
    }
    $support = Get-BridgeInstallerSupport
    . (Join-Path $support 'bootstrap-uv.ps1')
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        . (Join-Path $support 'bootstrap-capture.ps1')
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $budget = 30000
    $capture = {
        param([string]$FilePath, [string[]]$ArgList, [hashtable]$Environment)
        $remaining = $budget - $clock.ElapsedMilliseconds
        if ($remaining -le 1) { throw [TimeoutException]::new('WATCHDOG: uninstall bootstrap deadline.') }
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
    if (-not $uv) { return $null }
    return Resolve-NativeBootstrapPython -Action uninstall -Root $InstallRoot `
        -BootstrapDirectory $support -UvPath $uv -InvokeCaptured $capture
}

function Invoke-FiniteRuntimeUninstall {
    param([string]$InstallRoot, [switch]$Check)
    $helper = Join-Path $PSScriptRoot 'installer_engine_uninstall.py'
    if (-not (Test-Path -LiteralPath $helper)) {
        $helper = Join-Path $PSScriptRoot '..\..\..\libs\installer-engine\installer_engine_uninstall.py'
    }
    $python = Get-FiniteUninstallPython -InstallRoot $InstallRoot
    if (-not $python) { throw 'Uninstall requires the prepared uv-managed bootstrap Python 3.11+ outside runtime and prefix closure; nothing removed' }
    $mode = if ($Check) { '--check' } else { '--remove-runtime' }
    $output = Invoke-Hidden -FilePath $python -ArgList @(
        '-I', '-B', $helper, '--payload-root', (Split-Path -Parent $PSScriptRoot),
        '--plugin-id', 'agent-bridge', '--root', $InstallRoot,
        '--shell', (Get-Process -Id $PID).Path, $mode)
    if ($LASTEXITCODE -ne 0) { throw 'Finite runtime uninstall refused; see native diagnostic' }
    if ($output) { Write-Host $output.Trim() }
}
