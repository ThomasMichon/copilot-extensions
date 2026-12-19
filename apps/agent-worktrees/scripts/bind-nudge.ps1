# bind-nudge -- postToolUse hook (hooks.json). See bind-nudge.sh for the rationale.
#
# Detects an unbound-but-active worktree and emits an additionalContext nudge
# inviting the agent to run `agent-worktrees bind-session --worktree-dir=<dir>`.
# The bind is the agent's explicit act; this hook only detects and prompts.
# Fail-open: emits '{}' on any problem so a nudge never disturbs the tool result.

$ErrorActionPreference = 'SilentlyContinue'

function Emit-Empty { [Console]::Out.Write('{}'); exit 0 }

. (Join-Path $PSScriptRoot 'footprint-paths.ps1')
$_awRoot = if ($env:AGENT_RT_ROOT) { $env:AGENT_RT_ROOT } else { Resolve-CopilotExtensionRoot -Name 'agent-worktrees' }
$_r = Join-Path $_awRoot 'bin\resolve-runtime.ps1'
$python = if (Test-Path -LiteralPath $_r) {
    $_prevRt = $env:AGENT_RT_ROOT
    try { $env:AGENT_RT_ROOT = $_awRoot; . $_r; $AwPy } finally {
        if ($null -eq $_prevRt) { Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue } else { $env:AGENT_RT_ROOT = $_prevRt }
    }
} else { $null }
if (-not $python) { Emit-Empty }

# Read the postToolUse payload from stdin (only when redirected).
$payload = ''
if ([Console]::IsInputRedirected) {
    try { $payload = [Console]::In.ReadToEnd() } catch { }
}

$env:PYTHONPATH = ''  # package is installed in the venv (no lib/ shadow)
try {
    $out = $payload | & $python -m agent_worktrees bind-nudge --stdin 2>$null
    if ($out) { [Console]::Out.Write($out) } else { [Console]::Out.Write('{}') }
} catch { [Console]::Out.Write('{}') }

exit 0
