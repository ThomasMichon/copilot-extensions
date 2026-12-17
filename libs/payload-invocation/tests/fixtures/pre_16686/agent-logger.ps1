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