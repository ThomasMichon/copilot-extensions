$env:PYTHONUTF8 = '1'
$_root = '__ROOT__'
$env:AGENT_CODESPACES_HOME = $_root
$resolver = Join-Path $_root 'bin\resolve-runtime.ps1'
if (-not (Test-Path -LiteralPath $resolver -PathType Leaf) -or
    -not (Select-String -LiteralPath $resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
    [Console]::Error.WriteLine('[agent-codespaces] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
function _resolve_cs_py([string]$TraceMode = 'ready') {
    $env:AGENT_RT_ROOT = $_root
    $AgentRtPy = $null
    . $resolver -TraceMode $TraceMode
    return $AgentRtPy
}
function _run_cs_runtime([string]$Python, [string[]]$Arguments) {
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($PSVersionTable.PSVersion -lt [version]'7.3' -or
            (Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue) -eq 'Legacy') {
            # Legacy native argument passing retokenizes embedded quotes.
            $json = ConvertTo-Json -InputObject @($Arguments) -Compress
            $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
            $bootstrap = "import base64,json,runpy,sys;sys.argv=['agent_codespaces']+json.loads(base64.b64decode(sys.argv[1]));runpy.run_module('agent_codespaces',run_name='__main__',alter_sys=True)"
            & $Python -c $bootstrap $encoded
        } else {
            & $Python -m agent_codespaces @Arguments
        }
    } finally {
        $ErrorActionPreference = $previousEap
    }
    exit $LASTEXITCODE
}
$_py = _resolve_cs_py
if ($_py) { _run_cs_runtime -Python $_py -Arguments $args }
if ($env:AGENT_CODESPACES_NO_SELFPROVISION) { [Console]::Error.WriteLine('[agent-codespaces] runtime not provisioned (AGENT_CODESPACES_NO_SELFPROVISION set).'); exit 1 }
$_snap = ''
try { $_snap = ([IO.File]::ReadAllText((Join-Path $_root 'payload-dir'))).Trim() } catch {}
$_inst = if ($_snap) { Join-Path $_snap 'scripts\install.ps1' } else { '' }
if (-not ($_inst -and (Test-Path -LiteralPath $_inst))) { [Console]::Error.WriteLine('[agent-codespaces] cannot self-provision: snapshot installer not found. Re-enable the plugin, then retry.'); exit 127 }
$_probe = Join-Path $_snap 'scripts\installation-context\plugin-publication-probe.ps1'
if (-not (Test-Path -LiteralPath $_probe -PathType Leaf)) {
    [Console]::Error.WriteLine('[agent-codespaces] Runtime publication refused: snapshot admission helper is unavailable. Re-enable/update the plugin, then retry.')
    exit 126
}
$global:LASTEXITCODE = 0
& $_probe -PayloadRoot $_snap -PluginId 'agent-codespaces' -LegacyRoot $_root
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$_py = _resolve_cs_py normal
if ($_py) { _run_cs_runtime -Python $_py -Arguments $args }
[Console]::Error.WriteLine('[agent-codespaces] runtime not provisioned -- provisioning on first use (acquires uv + builds a venv; ~30-120s). Do not kill; extend your timeout.')
[Console]::Error.WriteLine('::agent-provisioning:: plugin=agent-codespaces eta_seconds=120 reason=first-use')
$_pwsh = Get-Command pwsh -ErrorAction SilentlyContinue
$_exe = if ($_pwsh) { $_pwsh.Source } else { 'powershell.exe' }
$mutex = [System.Threading.Mutex]::new($false, 'Local\Copilot.AgentCodespaces.Provision')
$held = $false
$_provisionRc = 0
try {
    try { $held = $mutex.WaitOne() } catch [System.Threading.AbandonedMutexException] { $held = $true }
    $_py = _resolve_cs_py
    if (-not $_py) {
        $previousEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $_exe -NoProfile -ExecutionPolicy Bypass -File $_inst provision -InstallDir $_root 2>&1 |
                ForEach-Object { [Console]::Error.WriteLine($_) }
        } finally {
            $ErrorActionPreference = $previousEap
        }
        $_provisionRc = $LASTEXITCODE
    }
} finally {
    if ($held) { try { $mutex.ReleaseMutex() } catch {} }
    $mutex.Dispose()
}
if ($_provisionRc -ne 0) {
    [Console]::Error.WriteLine("[agent-codespaces] provisioning failed (exit $_provisionRc).")
    exit $_provisionRc
}
$_py = _resolve_cs_py
if ($_py) { _run_cs_runtime -Python $_py -Arguments $args }
[Console]::Error.WriteLine('[agent-codespaces] provisioning did not yield a runtime. See the log above; retry, or run the snapshot installer manually.')
exit 1