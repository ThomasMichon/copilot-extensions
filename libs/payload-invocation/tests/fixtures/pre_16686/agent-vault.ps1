$env:PYTHONUTF8 = '1'
$_root = '__ROOT__'
$_resolver = Join-Path $_root 'bin\resolve-runtime.ps1'
if (-not (Test-Path -LiteralPath $_resolver -PathType Leaf) -or
    -not (Select-String -LiteralPath $_resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
    [Console]::Error.WriteLine('[agent-vault] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
function _Resolve-Py([string]$TraceMode = 'ready') {
    $AgentRtPy = $null
    if (Test-Path -LiteralPath $_resolver) { $env:AGENT_RT_ROOT = $_root; . $_resolver -TraceMode $TraceMode }
    return $AgentRtPy
}
if ('agent-vault' -ceq 'agent-vault') { $env:AGENT_VAULT_HOME = $_root }
$_py = _Resolve-Py
if ($_py) { & $_py -m agent_vault @args; exit $LASTEXITCODE }
$_scopeRequested = $false
foreach ($_argument in $args) {
    if ([string]$_argument -ceq '--') { break }
    if ([string]$_argument -ceq '--configuration-root' -or
        ([string]$_argument).StartsWith('--configuration-root=', [StringComparison]::Ordinal)) {
        $_scopeRequested = $true
    }
}
if ($_scopeRequested -or ($args.Count -gt 0 -and [string]$args[0] -ceq 'invocation-contract')) {
    $_snap = ''
    try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
    $_gate = if ($_snap) { Join-Path $_snap 'scripts\runtime-gate.ps1' } else { '' }
    if ($_gate -and (Test-Path -LiteralPath $_gate -PathType Leaf) -and
        (Select-String -LiteralPath $_gate -SimpleMatch '# Configuration root contract: vault-context-v1' -Quiet)) {
        $env:AGENT_VAULT_HOME = $_root
        $env:AGENT_VAULT_PAYLOAD_ROOT = $_snap
        & $_gate @args
        exit $LASTEXITCODE
    }
    [Console]::Error.WriteLine('[agent-vault] native repository context/contract support is unavailable; update the owning snapshot before retrying.')
    exit 2
}
if ($env:AGENT_VAULT_NO_SELFPROVISION) { [Console]::Error.WriteLine('[agent-vault] runtime not provisioned (AGENT_VAULT_NO_SELFPROVISION set).'); exit 1 }
$_snap = ''
try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_inst = if ($_snap) { Join-Path $_snap 'scripts\install.ps1' } else { '' }
if (-not ($_inst -and (Test-Path -LiteralPath $_inst -PathType Leaf))) {
    [Console]::Error.WriteLine("[agent-vault] cannot self-provision: owning snapshot installer unavailable: $_inst")
    exit 127
}
$_probe = Join-Path $_snap 'scripts\installation-context\plugin-publication-probe.ps1'
if (-not (Test-Path -LiteralPath $_probe -PathType Leaf)) {
    [Console]::Error.WriteLine('[agent-vault] Runtime publication refused: snapshot admission helper is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
$global:LASTEXITCODE = 0
& $_probe -PayloadRoot $_snap -PluginId 'agent-vault' -LegacyRoot $_root
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$_gate = Join-Path $_snap 'scripts\runtime-gate.ps1'
if (-not (Test-Path -LiteralPath $_gate -PathType Leaf) -or
    -not (Select-String -LiteralPath $_gate -SimpleMatch '# Installation driver contract: vault-first-use-v1' -Quiet)) {
    [Console]::Error.WriteLine('[agent-vault] owning snapshot dispatcher is unavailable; repair the owning payload.')
    exit 126
}
$env:AGENT_VAULT_HOME = $_root
$env:AGENT_VAULT_PAYLOAD_ROOT = $_snap
& $_gate @args
exit $LASTEXITCODE
$_py = _Resolve-Py normal
if ($_py) { & $_py -m agent_vault @args; exit $LASTEXITCODE }
if (-not (Test-Path -LiteralPath $_root)) { New-Item -ItemType Directory -Path $_root -Force | Out-Null }
$_lockPath = Join-Path $_root '.provision.lock'
$_lock = $null
while (-not $_lock) {
    try {
        $_lock = [IO.File]::Open($_lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch {
        Start-Sleep -Milliseconds 200
    }
}
$_provisionRc = 0
try {
    $_py = _Resolve-Py
    if (-not $_py) {
        $_snap = ''
        try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
        $_inst = if ($_snap) { Join-Path $_snap 'scripts\install.ps1' } else { '' }
        if (-not ($_inst -and (Test-Path -LiteralPath $_inst))) {
            [Console]::Error.WriteLine("[agent-vault] cannot self-provision: owning snapshot installer unavailable: $_inst")
            $_provisionRc = 127
        } else {
            [Console]::Error.WriteLine('[agent-vault] runtime not provisioned -- provisioning on first use (acquires uv + builds a venv; ~30-120s). Do not kill; extend your timeout.')
            [Console]::Error.WriteLine('::agent-provisioning:: plugin=agent-vault eta_seconds=120 reason=first-use')
                        $_hostExe = $null
                        try {
                            $_whereExe = Join-Path $env:SystemRoot 'System32\where.exe'
                            if (Test-Path -LiteralPath $_whereExe) {
                                $_found = & $_whereExe pwsh 2>$null | Select-Object -First 1
                                if ($_found -and (Test-Path -LiteralPath $_found)) { $_hostExe = $_found }
                            }
                        } catch {}
                        if (-not $_hostExe) {
                            $_hostExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
                        }
                        & $_hostExe -NoProfile -ExecutionPolicy Bypass -File $_inst provision -InstallDir $_root 2>&1 | ForEach-Object { [Console]::Error.WriteLine($_) }
                        $_provisionRc = $LASTEXITCODE
                        if ($_provisionRc -eq 0) { $_py = _Resolve-Py }
                    }
    }
} finally {
    if ($_lock) { $_lock.Dispose() }
}
if ($_provisionRc -ne 0) { exit $_provisionRc }
if ($_py) { & $_py -m agent_vault @args; exit $LASTEXITCODE }
[Console]::Error.WriteLine('[agent-vault] provisioning completed without a resolvable runtime.')
exit 1