$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PYTHONUTF8 = '1'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
$_root = '__ROOT__'
# -File's redirected native stdin is not an object pipeline.
$_pipelineInput = $MyInvocation.ExpectingInput -and $MyInvocation.Line
$_source = '__PUBLISHER__'
$_qualifiedSource = $false
$_previousRuntimeRoot = $env:AGENT_RT_ROOT
try {
$_snap = ''
try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_payload = $_snap
# Older ordinary snapshots have no source receipt. Prefer their exact publisher
# while it exists; never discover a different marketplace through PATH or a glob.
if (-not $_qualifiedSource -and
    (-not $_snap -or -not [IO.File]::Exists((Join-Path $_snap 'snapshot-provenance.json')))) {
    $_payload = if ([IO.File]::Exists((Join-Path $_source 'scripts\runtime-gate.ps1'))) { $_source } else { '' }
}
$_gate = if ($_payload) { Join-Path $_payload 'scripts\runtime-gate.ps1' } else { '' }
if (-not $_gate -or -not [IO.File]::Exists($_gate) -or -not (
    Select-String -LiteralPath $_gate -SimpleMatch '# Installation driver contract: bridge-first-use-v1' -Quiet
)) {
    if (-not $env:COPILOT_EXTENSIONS_CONTEXT) {
        $_resolver = Join-Path $_root 'bin\resolve-runtime.ps1'
        if ([IO.File]::Exists($_resolver) -and
            (Select-String -LiteralPath $_resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
            $env:AGENT_RT_ROOT = $_root
            $AgentRtPy = $null
            . $_resolver -TraceMode ready
            if ($AgentRtPy) {
                $env:AGENT_BRIDGE_INSTALL_DIR = $_root
                $env:AGENT_BRIDGE_CONFIG_DIR = $_root
                $env:AGENT_BRIDGE_CONNECT_LOG = Join-Path $_root 'logs\connect.log'
                Remove-Item Env:AGENT_BRIDGE_INSTALLATION_ID -ErrorAction SilentlyContinue
                $_nativeArgs = $args
                $_argumentMode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
                if (-not $_argumentMode -or $_argumentMode -eq 'Legacy') {
                    $_nativeArgs = @($args | ForEach-Object {
                        '"' + [regex]::Replace([regex]::Replace([string]$_, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
                    })
                }
                $_previousEap = $ErrorActionPreference
                $ErrorActionPreference = 'Continue'
                try {
                    if ($_pipelineInput) { (Get-Variable input -ValueOnly) | & $AgentRtPy -m agent_bridge @_nativeArgs } else { & $AgentRtPy -m agent_bridge @_nativeArgs }
                } finally {
                    $ErrorActionPreference = $_previousEap
                }
                exit $LASTEXITCODE
            }
        }
    }
    [Console]::Error.WriteLine('[agent-bridge] retained runtime gate lacks the queued command contract. Re-enable/update the owning plugin, then retry.')
    exit 126
}
$env:AGENT_BRIDGE_INSTALL_DIR = $_root
$env:AGENT_BRIDGE_CONFIG_DIR = $_root
$env:AGENT_BRIDGE_PAYLOAD_ROOT = $_payload
if ($_pipelineInput) { (Get-Variable input -ValueOnly) | & $_gate @args } else { & $_gate @args }
exit $LASTEXITCODE
} finally {
    $env:AGENT_RT_ROOT = $_previousRuntimeRoot
}