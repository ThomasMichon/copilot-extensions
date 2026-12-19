# Anchor hygiene check -- runs on session start via hooks.json
# Warns if the anchor repo has uncommitted changes or stash entries.
# Always exits 0 (warning only, never blocks session start).

$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot 'footprint-paths.ps1')
$_awRoot = if ($env:AGENT_RT_ROOT) { $env:AGENT_RT_ROOT } else { Resolve-CopilotExtensionRoot -Name 'agent-worktrees' }
$_r = Join-Path $_awRoot 'bin\resolve-runtime.ps1'
$venvPython = if (Test-Path -LiteralPath $_r) {
    $_prevRt = $env:AGENT_RT_ROOT
    try { $env:AGENT_RT_ROOT = $_awRoot; . $_r; $AwPy } finally {
        if ($null -eq $_prevRt) { Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue } else { $env:AGENT_RT_ROOT = $_prevRt }
    }
} else { $null }
if (-not $venvPython) { exit 0 }

$env:PYTHONPATH = ''  # package is installed in the venv (no lib/ shadow)
try {
    & $venvPython -m agent_worktrees anchor-check --quiet 2>$null
} catch {
    # Never block session start
}

exit 0
