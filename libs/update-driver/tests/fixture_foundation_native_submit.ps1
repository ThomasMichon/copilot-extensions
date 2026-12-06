param([string]$Root, [string]$Plugin)
$ErrorActionPreference = 'Stop'
. (Join-Path $Plugin 'src\update_driver\foundation.ps1')
$worker = Start-NativeFoundationProducer -Root $Root -Plugin $Plugin -NativeBootstrap
try {
    if (-not $worker.WaitForExit(120000)) { throw 'Fixture native producer did not finish.' }
    exit $worker.ExitCode
} finally {
    try {
        if (-not $worker.HasExited) {
            $worker.Kill()
            if (-not $worker.WaitForExit(15000)) { throw 'Fixture native producer did not retire.' }
        }
    } finally { $worker.Dispose() }
}
