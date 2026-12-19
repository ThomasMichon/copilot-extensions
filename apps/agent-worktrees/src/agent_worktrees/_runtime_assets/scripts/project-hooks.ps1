# Project hooks runner -- runs on session start via hooks.json
# Discovers and executes per-project session-start hooks from the
# project config directory (~/.{project}/hooks/session-start.ps1).
# Compatible with PowerShell 5.1+ and pwsh 7+.

$ErrorActionPreference = 'SilentlyContinue'

# Resolve the project from CWD (git-like); this hook runs in the worktree.
. (Join-Path $PSScriptRoot 'footprint-paths.ps1')
$_awRoot = if ($env:AGENT_RT_ROOT) { $env:AGENT_RT_ROOT } else { Resolve-CopilotExtensionRoot -Name 'agent-worktrees' }
$_r = Join-Path $_awRoot 'bin\resolve-runtime.ps1'
$python = if (Test-Path -LiteralPath $_r) {
    $_prevRt = $env:AGENT_RT_ROOT
    try { $env:AGENT_RT_ROOT = $_awRoot; . $_r; $AwPy } finally {
        if ($null -eq $_prevRt) { Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue } else { $env:AGENT_RT_ROOT = $_prevRt }
    }
} else { $null }
if (-not $python) { exit 0 }
$env:PYTHONPATH = ''
$ProjectName = (& $python -m agent_worktrees get project 2>$null | Select-Object -First 1)
if (-not $ProjectName) { exit 0 }

$HookPath = Join-Path $env:USERPROFILE ".$ProjectName\hooks\session-start.ps1"
if (-not (Test-Path $HookPath)) { exit 0 }

try {
    & $HookPath
} catch { }

exit 0
