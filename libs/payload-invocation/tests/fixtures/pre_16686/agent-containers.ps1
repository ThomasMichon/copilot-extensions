$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$_root = '__ROOT__'
$_source = '__PUBLISHER__'
$_boundContext = ''
$_boundMode = 'legacy'
if ($_boundContext) {
    if ($env:COPILOT_EXTENSIONS_CONTEXT -and
        -not [string]::Equals($env:COPILOT_EXTENSIONS_CONTEXT, $_boundContext, [StringComparison]::OrdinalIgnoreCase)) {
        [Console]::Error.WriteLine('[agent-containers] requested context does not match the bound global command.')
        exit 126
    }
    $env:COPILOT_EXTENSIONS_CONTEXT = $_boundContext
}
$_pointer = Join-Path $_root 'payload-dir'
$_snap = if ([IO.File]::Exists($_pointer)) { [IO.File]::ReadAllText($_pointer).Trim() } else { '' }
$_payload = $_snap
# Old ordinary snapshots have no canonical source receipt. Use only their
# captured publisher, never another marketplace or an ambient PATH command.
if (-not $_snap -or -not [IO.File]::Exists((Join-Path $_snap 'snapshot-provenance.json'))) {
    $_payload = if ($_snap -and [IO.File]::Exists((Join-Path $_source 'scripts\runtime-gate.ps1'))) { $_source } else { '' }
}
$_gate = if ($_payload) { Join-Path $_payload 'scripts\runtime-gate.ps1' } else { '' }
if (-not $_gate -or -not [IO.File]::Exists($_gate)) {
    if ($_boundMode -ceq 'legacy' -and -not $env:COPILOT_EXTENSIONS_CONTEXT) {
        $_resolver = Join-Path $_root 'bin\resolve-runtime.ps1'
        if ([IO.File]::Exists($_resolver) -and
            (Select-String -LiteralPath $_resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
            $env:AGENT_RT_ROOT = $_root
            $AgentRtPy = $null
            try {
                . $_resolver -TraceMode ready
            } catch {
                [Console]::Error.WriteLine("[agent-containers] runtime resolver failed; update the owning installation: $($_.Exception.Message)")
                exit 126
            }
            if ($AgentRtPy) {
                $env:AGENT_CONTAINERS_HOME = $_root
                $env:AGENT_CONTAINERS_STATE_DIR = $_root
                $_nativeArgs = $args
                $_argumentMode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
                if (-not $_argumentMode -or $_argumentMode -eq 'Legacy') {
                    $_nativeArgs = @($args | ForEach-Object {
                        '"' + [regex]::Replace([regex]::Replace([string]$_, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
                    })
                }
                $_previousEap = $ErrorActionPreference
                $ErrorActionPreference = 'Continue'
                try { & $AgentRtPy -m agent_containers @_nativeArgs } finally { $ErrorActionPreference = $_previousEap }
                exit $LASTEXITCODE
            }
        }
    }
    [Console]::Error.WriteLine('[agent-containers] retained runtime gate is unavailable. Re-enable/update the owning plugin, then retry.')
    exit 126
}
$env:AGENT_CONTAINERS_HOME = $_root
$env:AGENT_CONTAINERS_STATE_DIR = $_root
$env:AGENT_CONTAINERS_PAYLOAD_ROOT = $_payload
& $_gate @args
exit $LASTEXITCODE