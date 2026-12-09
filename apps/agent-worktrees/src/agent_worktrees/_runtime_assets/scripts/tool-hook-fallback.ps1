# Used only when the exec launcher cannot start the Python client.
param([ValidateSet('preToolUse', 'postToolUse')][string]$Event)
$ErrorActionPreference = 'Stop'
try {
    if ($Event -ceq 'preToolUse') {
        & ([IO.Path]::Combine($PSScriptRoot, 'pre-tool-hook.ps1'))
    } else {
        $utf8 = [Text.UTF8Encoding]::new($false, $true)
        $reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), $utf8, $false)
        try { $raw = $reader.ReadToEnd() } finally { $reader.Dispose() }
        . ([IO.Path]::Combine($PSScriptRoot, 'post-tool-hook.ps1'))
        Invoke-PostToolHook -Raw $raw
    }
} catch {
    [Console]::Error.WriteLine('[agent-worktrees] Native tool hook unavailable or failed; evaluation is unconfirmed; no retry was run.')
}
exit 0
