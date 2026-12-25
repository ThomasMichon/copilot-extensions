# Side-effect-only sessionStart wrapper: invokes write_session_guidance.py,
# UNLESS a warm per-repository guidance cache lets this wrapper serve the
# session-scoped file directly without spawning python at all (process-count
# reduction; see a sibling investigation tracked in the private Copilot CLI
# runtime repo, not publicly linked here).
# write_session_guidance.py remains the sole authority for the cache's format
# and every safety invariant (session-id shape, symlink/reparse defense,
# atomic replace, byte budget); this fast path mirrors those checks narrowly
# and falls through to the unchanged python path at the first sign of
# anything unexpected -- it never weakens what python would have done.
$ErrorActionPreference = 'SilentlyContinue'

$root = if ($env:COPILOT_PLUGIN_ROOT) {
    $env:COPILOT_PLUGIN_ROOT
} elseif ($env:PLUGIN_ROOT) {
    $env:PLUGIN_ROOT
} elseif ($env:CLAUDE_PLUGIN_ROOT) {
    $env:CLAUDE_PLUGIN_ROOT
} else {
    Split-Path -Parent $PSScriptRoot
}
$script = Join-Path (Join-Path $root 'scripts') 'write_session_guidance.py'

$MaxInputBytes = 65536
$GuidanceMaxBytes = 4096
$CacheFormatVersion = 4
$GuidanceHeader = "# AI attribution session guidance`n`n"
$SessionIdPattern = '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'

function Invoke-PythonFallback {
    param([string]$StdinText)
    $helper = Join-Path (Join-Path $root 'scripts') 'hook-uv-python.ps1'
    if (-not (Test-Path -LiteralPath $helper -PathType Leaf) -or
        -not (Test-Path -LiteralPath $script -PathType Leaf)) {
        [Console]::Out.Write('{}')
        return
    }
    try {
        . $helper
        Invoke-HookUvPython -ArgumentList @($script) -InputText $StdinText
        if ($LASTEXITCODE -ne 0) {
            [Console]::Out.Write('{}')
        }
    } catch {
        [Console]::Out.Write('{}')
    }
}

# Read the whole payload up front (bounded, mirroring the python writer's own
# bound): a cache hit never invokes python, and a miss/fallback must re-supply
# the exact bytes already drained from the real stdin stream.
$stdinText = $null
try {
    $stdinText = [Console]::In.ReadToEnd()
} catch {
    $stdinText = $null
}
if (
    $null -eq $stdinText -or
    [System.Text.Encoding]::UTF8.GetByteCount($stdinText) -gt $MaxInputBytes
) {
    Invoke-PythonFallback -StdinText $stdinText
    exit 0
}

$fastPathOk = $false
try {
    $payload = $stdinText | ConvertFrom-Json -ErrorAction Stop
    $sessionId = $payload.sessionId
    $cwd = $payload.cwd
    if (
        $sessionId -is [string] -and $sessionId -match $SessionIdPattern -and
        $cwd -is [string] -and $cwd.Length -gt 0 -and
        -not [bool]$env:AI_ATTRIBUTION_FORCE_REFRESH
    ) {
        $resolvedHome = if ($env:USERPROFILE) { $env:USERPROFILE } elseif ($env:HOME) { $env:HOME } else { $null }
        if ($resolvedHome) {
            # Repo cache key: same derivation as write_session_guidance.py's
            # _repo_cache_key -- git toplevel when resolvable, else raw cwd,
            # SHA-256 of the UTF-8 bytes, first 16 hex chars.
            $repoRoot = $cwd
            try {
                $top = & git -C $cwd rev-parse --show-toplevel 2>$null
                if ($LASTEXITCODE -eq 0 -and $top) {
                    $repoRoot = ($top | Select-Object -First 1).Trim()
                }
            } catch {}
            $sha256 = [System.Security.Cryptography.SHA256]::Create()
            try {
                $bytes = [System.Text.Encoding]::UTF8.GetBytes($repoRoot)
                $hashBytes = $sha256.ComputeHash($bytes)
            } finally {
                $sha256.Dispose()
            }
            $key = -join ($hashBytes | ForEach-Object { $_.ToString('x2') })
            $key = $key.Substring(0, 16)

            $copilotBase = Join-Path $resolvedHome '.copilot'
            if ($env:COPILOT_HOME -and $env:COPILOT_HOME.Trim()) {
                $ch = $env:COPILOT_HOME
                if ($ch -notmatch '^[A-Za-z]:[\\/]') { throw 'Invalid COPILOT_HOME' }
                $anc = [IO.Path]::GetFullPath($ch)
                while ($anc) {
                    $ancItem = Get-Item -LiteralPath $anc -Force -ErrorAction SilentlyContinue
                    if ($ancItem -and (
                        $ancItem.Attributes.HasFlag([System.IO.FileAttributes]::ReparsePoint) -or
                        -not $ancItem.PSIsContainer
                    )) {
                        throw 'COPILOT_HOME traverses an unsafe path'
                    }
                    $anc = [IO.Path]::GetDirectoryName($anc)
                }
                $copilotBase = [IO.Path]::GetFullPath($ch)
            }
            $cacheDir = Join-Path $copilotBase 'ai-attribution-cache'
            $cachePath = Join-Path $cacheDir "$key.json"
            if (Test-Path -LiteralPath $cachePath -PathType Leaf) {
                $cacheItem = Get-Item -LiteralPath $cachePath -Force -ErrorAction Stop
                if (-not $cacheItem.Attributes.HasFlag([System.IO.FileAttributes]::ReparsePoint)) {
                    $data = Get-Content -LiteralPath $cachePath -Raw -Encoding UTF8 -ErrorAction Stop |
                        ConvertFrom-Json -ErrorAction Stop
                    $ttl = 0.0
                    if ($env:AI_ATTRIBUTION_CACHE_TTL_SECONDS) {
                        try { $ttl = [double]$env:AI_ATTRIBUTION_CACHE_TTL_SECONDS } catch { $ttl = 0.0 }
                    }
                    if ($ttl -le 0) { $ttl = 3600.0 }
                    $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
                    if (
                        $data.version -eq $CacheFormatVersion -and
                        $null -ne $data.computed_at -and
                        $data.guidance -is [string] -and
                        ($now - [double]$data.computed_at) -le $ttl
                    ) {
                        $guidance = $data.guidance
                        if ($null -ne $data.profile_environment) {
                            $context = $data.profile_environment
                            if (
                                $context.version -ne 2 -or
                                $context.copilot_home -cne [string]$env:COPILOT_HOME -or
                                $context.home_environment -ne $resolvedHome -or
                                $context.repo -ne $repoRoot -or
                                $context.cwd -ne [System.IO.Directory]::GetCurrentDirectory() -or
                                $context.dirs -ne [string]$env:COPILOT_CUSTOM_INSTRUCTIONS_DIRS -or
                                $context.xdg -ne [string]$env:XDG_CONFIG_HOME -or
                                $context.appdata -ne [string]$env:APPDATA -or
                                $data.profile_guidance -isnot [string] -or
                                $data.profile_header -notin @($GuidanceHeader, "Disclose AI for ALL contributions.`n`n") -or
                                @($data.profile_probes).Count -lt 1
                            ) { throw 'Profile discovery context changed' }
                            foreach ($probe in $data.profile_probes) {
                                $profilePath = $probe.path
                                $componentPath = $profilePath
                                $isLeaf = $true
                                while ($componentPath) {
                                    $component = Get-Item -LiteralPath $componentPath -Force -ErrorAction SilentlyContinue
                                    if ($component -and (
                                        $component.Attributes.HasFlag([System.IO.FileAttributes]::ReparsePoint) -or
                                        (-not $isLeaf -and -not $component.PSIsContainer)
                                    )) {
                                        throw 'Unsafe profile path'
                                    }
                                    $isLeaf = $false
                                    $parentPath = Split-Path -Parent $componentPath
                                    if ($parentPath -eq $componentPath) { break }
                                    $componentPath = $parentPath
                                }
                                if ($probe.kind -eq 'excluded') { continue }
                                if ($null -eq $probe.sha256) {
                                    if (Get-Item -LiteralPath $profilePath -Force -ErrorAction SilentlyContinue) {
                                        throw 'A profile appeared'
                                    }
                                    continue
                                }
                                $component = Get-Item -LiteralPath $profilePath -Force -ErrorAction Stop
                                if ($component.PSIsContainer -or $component.Length -gt 65536) {
                                    throw 'Invalid profile file'
                                }
                                if (
                                    (Get-FileHash -LiteralPath $profilePath -Algorithm SHA256 -ErrorAction Stop).Hash -ne $probe.sha256
                                ) { throw 'Profile content changed' }
                            }
                            $guidance = $data.profile_guidance
                            $GuidanceHeader = $data.profile_header
                        } else {
                            throw 'Profile discovery has not completed'
                        }
                        $content = $GuidanceHeader + $guidance + "`n"
                        if (
                            [System.Text.Encoding]::UTF8.GetByteCount($content) -gt $GuidanceMaxBytes -and
                            $guidance
                        ) {
                            $content = $GuidanceHeader + (
                                "Current AI attribution guidance was omitted because it exceeded " +
                                "the bounded file budget. Treat guidance as unavailable for this " +
                                "session-start invocation.`n"
                            )
                        }

                        # Session-scoped target: create each level and refuse
                        # (falling through to the unchanged python path) at
                        # the first sign of a symlink/reparse point.
                        $copilotRoot = $copilotBase
                        $stateRoot = Join-Path $copilotRoot 'session-state'
                        $sessionRoot = Join-Path $stateRoot $sessionId
                        $instructionsDir = Join-Path $sessionRoot 'instructions'
                        $targetDir = Join-Path $instructionsDir 'ai-attribution'
                        $safe = $true
                        foreach ($dir in @($copilotRoot, $stateRoot, $sessionRoot, $instructionsDir, $targetDir)) {
                            New-Item -ItemType Directory -Force -Path $dir -ErrorAction Stop | Out-Null
                            $dirItem = Get-Item -LiteralPath $dir -Force -ErrorAction Stop
                            if ($dirItem.Attributes.HasFlag([System.IO.FileAttributes]::ReparsePoint)) {
                                $safe = $false
                                break
                            }
                        }
                        if ($safe) {
                            $target = Join-Path $targetDir 'session-guidance.instructions.md'
                            $temp = Join-Path $targetDir (
                                '.session-guidance.' + [System.IO.Path]::GetRandomFileName() + '.tmp'
                            )
                            [System.IO.File]::WriteAllText(
                                $temp, $content, [System.Text.UTF8Encoding]::new($false)
                            )
                            Move-Item -LiteralPath $temp -Destination $target -Force -ErrorAction Stop
                            $fastPathOk = $true
                        }
                    }
                }
            }
        }
    }
} catch {
    $fastPathOk = $false
}

if ($fastPathOk) {
    [Console]::Out.Write('{}')
} else {
    Invoke-PythonFallback -StdinText $stdinText
}
exit 0
