# Canonical footprint-aware root resolution helper for PowerShell scripts.
# Honors ~/.copilot-extensions/install-footprint ('new' -> ~/.copilot-extensions/apps/<tool>,
# registry -> ~/.copilot-extensions/registry; 'legacy' -> ~/.<tool>).

function Get-CopilotExtensionsFootprint {
    param([string]$HomeDir)
    $base = if ($HomeDir) { $HomeDir } elseif ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    $selector = Join-Path (Join-Path $base '.copilot-extensions') 'install-footprint'
    if (Test-Path -LiteralPath $selector -PathType Leaf) {
        try {
            $item = Get-Item -LiteralPath $selector -Force -ErrorAction Stop
            if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $item.Length -le 64) {
                $stream = [IO.File]::Open($selector, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                try {
                    $buf = New-Object byte[] 65
                    $read = 0
                    while ($read -lt $buf.Length) {
                        $n = $stream.Read($buf, $read, $buf.Length - $read)
                        if ($n -eq 0) { break }
                        $read += $n
                    }
                } finally { $stream.Dispose() }
                if ($read -le 64) {
                    $utf8 = New-Object Text.UTF8Encoding($false, $true)
                    $val = $utf8.GetString($buf, 0, $read)
                    if ($val -cmatch '^new(?:\r?\n)?\z') { return 'new' }
                }
            }
        } catch { }
    }
    return 'legacy'
}

function Resolve-CopilotExtensionRoot {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$HomeDir,
        [switch]$IgnoreEnv
    )
    if (-not $IgnoreEnv) {
        $envMap = @{
            'worktree-manager'    = @('WORKTREE_MANAGER_ROOT')
            'agent-worktrees'     = @('AGENT_WORKTREES_ROOT')
            'agent-bridge'        = @('AGENT_BRIDGE_INSTALL_DIR', 'AGENT_BRIDGE_HOME')
            'agent-dispatch'      = @('AGENT_DISPATCH_INSTALL_DIR', 'AGENT_DISPATCH_HOME')
            'agent-codespaces'    = @('AGENT_CODESPACES_HOME')
            'agent-containers'    = @('AGENT_CONTAINERS_HOME')
            'agent-index'         = @('AGENT_INDEX_HOME')
            'agent-logger'        = @('AGENT_LOGGER_HOME')
            'agent-machines'      = @('AGENT_MACHINES_HOME')
            'agent-mcp'           = @('AGENT_MCP_INSTALL_DIR', 'AGENT_MCP_HOME')
            'agent-pull-requests' = @('AGENT_PULL_REQUESTS_HOME')
            'agent-ssh'           = @('AGENT_SSH_HOME')
            'agent-vault'         = @('AGENT_VAULT_HOME')
        }
        if ($envMap.ContainsKey($Name)) {
            foreach ($varName in $envMap[$Name]) {
                $val = [Environment]::GetEnvironmentVariable($varName)
                if ($val -and $val.Trim()) { return $val.Trim() }
            }
        }
    }
    $base = if ($HomeDir) { $HomeDir } elseif ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    if ($Name -in @('agent-ssh', 'agent-ssh-service')) {
        return Join-Path $base ".$Name"
    }
    if ((Get-CopilotExtensionsFootprint -HomeDir $base) -eq 'new') {
        return Join-Path (Join-Path (Join-Path $base '.copilot-extensions') 'apps') $Name
    }
    return Join-Path $base ".$Name"
}

function Resolve-CopilotExtensionsRegistry {
    param([string]$HomeDir, [switch]$IgnoreEnv)
    if (-not $IgnoreEnv -and $env:AGENT_WORKTREES_HOME -and $env:AGENT_WORKTREES_HOME.Trim()) {
        return $env:AGENT_WORKTREES_HOME.Trim()
    }
    $base = if ($HomeDir) { $HomeDir } elseif ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    if ((Get-CopilotExtensionsFootprint -HomeDir $base) -eq 'new') {
        return Join-Path (Join-Path $base '.copilot-extensions') 'registry'
    }
    return Join-Path $base '.agent-worktrees'
}
