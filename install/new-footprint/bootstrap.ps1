[CmdletBinding()]
param(
    [string]$Repo = $env:HARNESS_REPO,
    [string]$KnowledgeRepo = $env:KNOWLEDGE_REPO,
    [string]$PromotedFootprint = $env:COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT,
    [string]$FeedProxy = $env:COPILOT_EXTENSIONS_FEED_PROXY,
    [string]$ToolchainConfig = $env:COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG,
    [string]$SrcRoot = '',
    [string]$Root = (Join-Path $HOME '.copilot-extensions'),
    [ValidatePattern('^(main|[0-9a-f]{40})$')][string]$BootstrapRevision = 'main',
    [switch]$ForceNewFootprint,
    [switch]$Stage,
    [switch]$ClearTrial
)
$ErrorActionPreference = 'Stop'
if ($PSBoundParameters.ContainsKey('PromotedFootprint') -and [string]::IsNullOrWhiteSpace($PromotedFootprint)) {
    throw 'Explicit -PromotedFootprint requires a nonempty path'
}
if ($PSBoundParameters.ContainsKey('FeedProxy') -and [string]::IsNullOrWhiteSpace($FeedProxy)) {
    throw 'Explicit -FeedProxy requires a nonempty HTTPS URL'
}
if ($PSBoundParameters.ContainsKey('ToolchainConfig') -and [string]::IsNullOrWhiteSpace($ToolchainConfig)) {
    throw 'Explicit -ToolchainConfig requires a nonempty file path'
}
if ($PSBoundParameters.ContainsKey('SrcRoot') -and [string]::IsNullOrWhiteSpace($SrcRoot)) {
    throw 'Explicit -SrcRoot requires a nonempty directory path'
}
$userProfile = if ([Environment]::OSVersion.Platform -eq 'Win32NT') { $env:USERPROFILE } else { $env:HOME }
if (-not $userProfile -or -not [IO.Path]::IsPathRooted($userProfile) -or
    -not [IO.Directory]::Exists($userProfile)) { throw 'Invalid user profile' }
$policyDir = Join-Path $userProfile '.copilot-extensions'
$policy = Join-Path $policyDir 'install-footprint'

function Get-FootprintMode {
    try { $directory = [IO.File]::GetAttributes($policyDir) }
    catch [IO.FileNotFoundException] { return 'legacy' }
    catch [IO.DirectoryNotFoundException] { return 'legacy' }
    if (-not ($directory -band [IO.FileAttributes]::Directory) -or
        ($directory -band [IO.FileAttributes]::ReparsePoint)) { throw "Invalid footprint selector directory: $policyDir" }
    try { $attributes = [IO.File]::GetAttributes($policy) }
    catch [IO.FileNotFoundException] { return 'legacy' }
    if ($attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
        throw "Invalid footprint selector path: $policy"
    }
    $size = ([IO.FileInfo]$policy).Length
    if ($size -ge 3 -and $size -le 8) {
        $text = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($policy))
        if ($text -cmatch '\A(new|legacy)(?:\r?\n)?\z') { return $Matches[1] }
    }
    throw "Invalid footprint selector: $policy"
}

if ((Get-FootprintMode) -ne 'new') {
    if (-not $ForceNewFootprint) {
        throw "New footprint not enabled in $policy. Use -ForceNewFootprint to opt in."
    }
    [IO.Directory]::CreateDirectory($policyDir) | Out-Null
    $tempPolicy = Join-Path $policyDir ('.install-footprint.' + [guid]::NewGuid().ToString('N'))
    $stream = [IO.File]::Open($tempPolicy, 'CreateNew', 'Write', 'None')
    try {
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes("new`n")
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        $null = Get-FootprintMode
        if ([IO.File]::Exists($policy)) { [IO.File]::Replace($tempPolicy, $policy, [NullString]::Value) }
        else { [IO.File]::Move($tempPolicy, $policy) }
    } finally { [IO.File]::Delete($tempPolicy) }
    if ((Get-FootprintMode) -ne 'new') { throw 'Footprint opt-in not confirmed' }
}

function Expand-BootstrapPath([string]$Value) {
    $trimmed = $Value.Trim()
    if ($trimmed -eq '~') { return [IO.Path]::GetFullPath($userProfile) }
    if ($trimmed.StartsWith('~/') -or $trimmed.StartsWith('~\')) {
        return [IO.Path]::GetFullPath((Join-Path $userProfile $trimmed.Substring(2)))
    }
    if ([IO.Path]::IsPathRooted($trimmed)) { return [IO.Path]::GetFullPath($trimmed) }
    return [IO.Path]::GetFullPath((Join-Path (Get-Location).Path $trimmed))
}

function Test-OrdinaryBoundedFile([string]$Path, [int]$MaxBytes) {
    try { $attrs = [IO.File]::GetAttributes($Path) }
    catch { return $false }
    if ($attrs -band ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) { return $false }
    return ([IO.FileInfo]$Path).Length -le $MaxBytes
}

function ConvertFrom-YamlScalar([string]$Raw) {
    $s = $Raw.Trim()
    if ($s.Length -ge 2 -and $s.StartsWith('"') -and $s.EndsWith('"')) {
        try { return ($s | ConvertFrom-Json) } catch { return $s.Substring(1, $s.Length - 2) }
    }
    if ($s.Length -ge 2 -and $s.StartsWith("'") -and $s.EndsWith("'")) {
        return $s.Substring(1, $s.Length - 2).Replace("''", "'")
    }
    return $s
}

function Get-YamlConfiguredSrcRoot([string]$Path) {
    if (-not (Test-OrdinaryBoundedFile $Path 65536)) { return $null }
    $inSourceRoots = $false
    foreach ($rawLine in [IO.File]::ReadAllLines($Path, [Text.Encoding]::UTF8)) {
        $line = $rawLine -replace '\s+#.*$', ''
        if ([string]::IsNullOrWhiteSpace($line) -or $line.TrimStart().StartsWith('#')) { continue }
        if ($line -cmatch '^srcroot\s*:\s*(.+?)\s*$') {
            $candidate = ConvertFrom-YamlScalar $Matches[1]
            if ($candidate) { return $candidate }
        }
        if ($line -cmatch '^source_roots\s*:\s*(.*)$') {
            $inline = $Matches[1].Trim()
            if ($inline -cmatch '^\[([^\],]+)') {
                $candidate = ConvertFrom-YamlScalar $Matches[1]
                if ($candidate) { return $candidate }
            }
            $inSourceRoots = $true
            continue
        }
        if ($inSourceRoots) {
            if ($line -cmatch '^\s*-\s+(.+?)\s*$') {
                $candidate = ConvertFrom-YamlScalar $Matches[1]
                if ($candidate) { return $candidate }
                $inSourceRoots = $false
            } elseif ($line -notmatch '^\s') {
                $inSourceRoots = $false
            }
        }
    }
    return $null
}

function Test-ValidFeedUrl([string]$Url) {
    return ($Url.Length -le 2048) -and
        ($Url -cmatch '^https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9._~:/+-]*)?$')
}

function Read-ToolchainValues([string]$FilePath) {
    try { $attrs = [IO.File]::GetAttributes($FilePath) }
    catch { throw "Toolchain configuration is unavailable: $FilePath" }
    if ($attrs -band ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) {
        throw "Toolchain configuration must be an ordinary file: $FilePath"
    }
    $bytes = [IO.File]::ReadAllBytes($FilePath)
    if ($bytes.Length -gt 16384) { throw 'Toolchain configuration exceeds 16384 bytes' }
    foreach ($byte in $bytes) {
        if ($byte -gt 126 -or ($byte -lt 32 -and $byte -notin @(9, 10, 13))) {
            throw 'Toolchain configuration must be plain ASCII text'
        }
    }
    $seen = @{}
    $sourceCount = 0
    $allowed = @('schema', 'python_index_url', 'python_install_mirror', 'uv_install_mirror', 'npm_registry')
    foreach ($rawLine in ([Text.Encoding]::ASCII.GetString($bytes) -split "`n")) {
        $line = $rawLine.TrimEnd("`r")
        if ([string]::IsNullOrWhiteSpace($line) -or $line.TrimStart().StartsWith('#')) { continue }
        if ($line -cnotmatch '^([a-z_]+)=([^\s]+)$') { throw 'Malformed toolchain configuration' }
        $key = $Matches[1]; $val = $Matches[2]
        if ($seen.ContainsKey($key) -or $key -cnotin $allowed) {
            throw 'Unknown or duplicate toolchain configuration key'
        }
        if ($key -ceq 'schema') {
            if ($val -cne '1') { throw 'Unsupported toolchain configuration schema' }
        } else {
            if (-not (Test-ValidFeedUrl $val)) { throw 'Unsupported toolchain configuration source URL' }
            $sourceCount++
        }
        $seen[$key] = $val
    }
    if ($seen['schema'] -cne '1' -or $sourceCount -lt 1) {
        throw 'Toolchain configuration requires schema=1 and at least one source'
    }
    $seen.Remove('schema')
    return $seen
}

$headless = [bool]($env:SSH_CONNECTION -or $env:SSH_CLIENT -or $env:SSH_TTY -or
    $env:COPILOT_AGENT_SESSION_ID -or [Console]::IsInputRedirected -or
    [Console]::IsOutputRedirected -or -not [Environment]::UserInteractive)

$hasRegisteredHarness = $false
$existingSrcRoot = $null
$receiptPath = Join-Path (Join-Path $Root 'registry') 'footprint.json'
if (Test-OrdinaryBoundedFile $receiptPath 65536) {
    try {
        $receipt = [Text.Encoding]::UTF8.GetString([IO.File]::ReadAllBytes($receiptPath)) | ConvertFrom-Json
        if ($receipt.default_project -is [string] -and -not [string]::IsNullOrWhiteSpace($receipt.default_project)) {
            $hasRegisteredHarness = $true
        }
        if ($receipt.srcroot -is [string] -and -not [string]::IsNullOrWhiteSpace($receipt.srcroot)) {
            $existingSrcRoot = $receipt.srcroot.Trim()
        }
    } catch { }
}
if (-not $existingSrcRoot) {
    foreach ($candidateConfig in @(
        (Join-Path (Join-Path $Root 'registry') 'config.yaml'),
        (Join-Path (Join-Path $userProfile '.agent-worktrees') 'config.yaml') # footprint-path: allow legacy-srcroot-fallback
    )) {
        $found = Get-YamlConfiguredSrcRoot $candidateConfig
        if ($found) { $existingSrcRoot = $found; break }
    }
}

if (-not $ClearTrial) {
    if ([string]::IsNullOrWhiteSpace($Repo) -and -not $hasRegisteredHarness -and -not $headless) {
        $enteredRepo = Read-Host 'Target harness repository (GitHub owner/repo, HTTPS URL, local path, or Enter for Worktree Manager only)'
        if (-not [string]::IsNullOrWhiteSpace($enteredRepo)) { $Repo = $enteredRepo.Trim() }
    }
    if ($Repo) {
        $Repo = $Repo.Trim()
        if ($Repo -eq '~' -or $Repo.StartsWith('~/') -or $Repo.StartsWith('~\')) {
            $Repo = Expand-BootstrapPath $Repo
        }
        if (Test-Path -LiteralPath $Repo -PathType Container) {
            $Repo = (Get-Item -LiteralPath $Repo).FullName
        }
    }
    if ([string]::IsNullOrWhiteSpace($SrcRoot)) {
        if ($existingSrcRoot) {
            $SrcRoot = Expand-BootstrapPath $existingSrcRoot
            if (-not $headless) { Write-Host "Using configured source root: $SrcRoot" }
        } else {
            $defaultSrcRoot = Join-Path $userProfile 'src'
            if ($Repo -and (Test-Path -LiteralPath $Repo -PathType Container)) {
                $repoParent = Split-Path -Parent $Repo
                if ($repoParent -and
                    $repoParent -ne [IO.Path]::GetPathRoot($repoParent) -and
                    ([IO.Path]::GetFullPath($repoParent).TrimEnd('\') -ine [IO.Path]::GetFullPath($userProfile).TrimEnd('\'))) {
                    $defaultSrcRoot = $repoParent
                }
            }
            if (-not $headless) {
                $enteredSrcRoot = Read-Host "Source root directory for repositories [$defaultSrcRoot]"
                $SrcRoot = if ([string]::IsNullOrWhiteSpace($enteredSrcRoot)) { $defaultSrcRoot } else { Expand-BootstrapPath $enteredSrcRoot }
            } else {
                $SrcRoot = $defaultSrcRoot
            }
        }
    } else {
        $SrcRoot = Expand-BootstrapPath $SrcRoot
    }
} elseif ([string]::IsNullOrWhiteSpace($SrcRoot)) {
    $SrcRoot = Join-Path $userProfile 'src'
} else {
    $SrcRoot = Expand-BootstrapPath $SrcRoot
}

$toolchainEnv = @{}
$effectiveToolchainConfig = $null
if (-not $ClearTrial) {
    $tcValues = @{}
    if ($FeedProxy) {
        $FeedProxy = $FeedProxy.Trim()
        if (-not (Test-ValidFeedUrl $FeedProxy)) {
            throw 'FeedProxy must be a plain HTTPS URL without credentials, query strings, or fragments'
        }
        $tcValues['python_index_url'] = $FeedProxy
    }
    if ($ToolchainConfig) {
        $effectiveToolchainConfig = Expand-BootstrapPath $ToolchainConfig
    } elseif ($Repo -and (Test-Path -LiteralPath $Repo -PathType Container)) {
        $repoToolchain = Join-Path (Join-Path $Repo '.copilot-extensions') 'toolchain.conf'
        if ([IO.File]::Exists($repoToolchain) -or (Test-Path -LiteralPath $repoToolchain)) {
            $effectiveToolchainConfig = $repoToolchain
        }
    }
    if ($effectiveToolchainConfig) {
        $parsedTc = Read-ToolchainValues $effectiveToolchainConfig
        if ($tcValues['python_index_url'] -and $parsedTc['python_index_url'] -and
            ($tcValues['python_index_url'].TrimEnd('/') -cne $parsedTc['python_index_url'].TrimEnd('/'))) {
            throw 'Explicit -FeedProxy conflicts with python_index_url in ToolchainConfig'
        }
        foreach ($k in $parsedTc.Keys) {
            if (-not $tcValues.ContainsKey($k)) { $tcValues[$k] = $parsedTc[$k] }
        }
    }
    if ($tcValues.ContainsKey('python_index_url') -or $tcValues.ContainsKey('python_install_mirror')) {
        foreach ($envKey in @('UV_CONFIG_FILE', 'UV_NO_CONFIG')) {
            if ([Environment]::GetEnvironmentVariable($envKey)) {
                throw "$envKey requires explicit source reconciliation"
            }
        }
    }
    if ($tcValues.ContainsKey('python_index_url')) {
        $idx = $tcValues['python_index_url']
        $pipCfg = [Environment]::GetEnvironmentVariable('PIP_CONFIG_FILE')
        if ($pipCfg -and ($pipCfg.ToLowerInvariant() -in @('nul', '/dev/null'))) {
            throw 'PIP_CONFIG_FILE disables native configuration'
        }
        foreach ($envKey in @('UV_INDEX', 'UV_EXTRA_INDEX_URL', 'UV_FIND_LINKS', 'UV_INSECURE_HOST',
            'UV_NO_INDEX', 'PIP_EXTRA_INDEX_URL', 'PIP_FIND_LINKS', 'PIP_TRUSTED_HOST', 'PIP_NO_INDEX')) {
            if ([Environment]::GetEnvironmentVariable($envKey)) {
                throw "$envKey requires explicit source reconciliation"
            }
        }
        foreach ($envKey in @('UV_DEFAULT_INDEX', 'UV_INDEX_URL', 'PIP_INDEX_URL')) {
            $existingIndex = [Environment]::GetEnvironmentVariable($envKey)
            if ($existingIndex -and ($existingIndex.TrimEnd('/') -cne $idx.TrimEnd('/'))) {
                throw "$envKey conflicts with selected package feed proxy ($idx)"
            }
        }
        $toolchainEnv['UV_DEFAULT_INDEX'] = $idx
        $toolchainEnv['PIP_INDEX_URL'] = $idx
    }
    if ($tcValues.ContainsKey('python_install_mirror')) {
        $mirror = $tcValues['python_install_mirror']
        $existingMirror = [Environment]::GetEnvironmentVariable('UV_PYTHON_INSTALL_MIRROR')
        if ($existingMirror -and ($existingMirror.TrimEnd('/') -cne $mirror.TrimEnd('/'))) {
            throw "UV_PYTHON_INSTALL_MIRROR conflicts with toolchain configuration ($mirror)"
        }
        $toolchainEnv['UV_PYTHON_INSTALL_MIRROR'] = $mirror
    }
    if ($tcValues.ContainsKey('uv_install_mirror')) {
        $uvMirror = $tcValues['uv_install_mirror']
        foreach ($envKey in @('UV_DOWNLOAD_URL', 'INSTALLER_DOWNLOAD_URL', 'UV_INSTALLER_GHE_BASE_URL')) {
            if ([Environment]::GetEnvironmentVariable($envKey)) {
                throw "$envKey requires explicit source reconciliation"
            }
        }
        $existingUvMirror = [Environment]::GetEnvironmentVariable('UV_INSTALLER_GITHUB_BASE_URL')
        if ($existingUvMirror -and ($existingUvMirror.TrimEnd('/') -cne $uvMirror.TrimEnd('/'))) {
            throw "UV_INSTALLER_GITHUB_BASE_URL conflicts with toolchain configuration ($uvMirror)"
        }
        $toolchainEnv['UV_INSTALLER_GITHUB_BASE_URL'] = $uvMirror
    }
    if ($tcValues.ContainsKey('npm_registry')) {
        $npmReg = $tcValues['npm_registry']
        foreach ($envKey in @('npm_config_registry', 'NPM_CONFIG_REGISTRY')) {
            $existingNpm = [Environment]::GetEnvironmentVariable($envKey)
            if ($existingNpm -and ($existingNpm.TrimEnd('/') -cne $npmReg.TrimEnd('/'))) {
                throw "$envKey conflicts with toolchain configuration ($npmReg)"
            }
        }
        $toolchainEnv['npm_config_registry'] = $npmReg
    }
}

$argsForDriver = @('--root', $Root, '--srcroot', $SrcRoot)
if ($Repo) { $argsForDriver += @('--repo', $Repo) }
if ($KnowledgeRepo) { $argsForDriver += @('--knowledge-repo', $KnowledgeRepo) }
if ($PromotedFootprint) { $argsForDriver += @('--promoted-footprint', $PromotedFootprint) }
if ($FeedProxy) { $argsForDriver += @('--feed-proxy', $FeedProxy) }
if ($effectiveToolchainConfig) { $argsForDriver += @('--toolchain-config', $effectiveToolchainConfig) }
if ($Stage) { $argsForDriver += '--stage' }
if ($ClearTrial) { $argsForDriver += '--clear-trial' }
$temporary = $null
$savedAuthEnvironment = @{}
try {
    foreach ($key in @('GIT_DIR','GIT_WORK_TREE','GIT_COMMON_DIR','GIT_INDEX_FILE','GIT_OBJECT_DIRECTORY',
        'GIT_ALTERNATE_OBJECT_DIRECTORIES','GIT_PREFIX','GIT_CEILING_DIRECTORIES','GIT_DISCOVERY_ACROSS_FILESYSTEM',
        'GIT_SHALLOW_FILE','GIT_GRAFT_FILE','GIT_REPLACE_REF_BASE','GIT_CONFIG','GIT_NAMESPACE','GIT_QUARANTINE_PATH')) {
        $savedAuthEnvironment[$key] = [Environment]::GetEnvironmentVariable($key)
        Remove-Item -LiteralPath "Env:$key" -ErrorAction SilentlyContinue
    }
    foreach ($key in $toolchainEnv.Keys) {
        $savedAuthEnvironment[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $toolchainEnv[$key])
    }
    if (-not $ClearTrial) {
        $provided = $env:GH_TOKEN -or $env:GITHUB_TOKEN
        $settings = @{}
        if ($headless) {
            $settings['GIT_TERMINAL_PROMPT'] = '0'
            $settings['GCM_INTERACTIVE'] = 'never'
        }
        if ($headless -and $provided) {
            $settings['GIT_CONFIG_PARAMETERS'] = ($env:GIT_CONFIG_PARAMETERS + " 'credential.https://github.com.helper=' 'credential.https://github.com.helper=!gh auth git-credential'").Trim()
        }
        foreach ($key in $settings.Keys) {
            $savedAuthEnvironment[$key] = [Environment]::GetEnvironmentVariable($key)
            [Environment]::SetEnvironmentVariable($key, $settings[$key])
        }
        function Test-SelectedRepositoryAccess {
            $ErrorActionPreference = 'Continue'
            foreach ($value in @($Repo, $KnowledgeRepo)) {
                if (-not $value -or (Test-Path -LiteralPath $value -PathType Container)) { continue }
                if ($value -match '^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$') {
                    $url = "https://github.com/$value.git"
                } elseif ($value -match '^https://(github\.com/[^/?#]+/[^/?#]+|dev\.azure\.com/[^/?#]+/[^/?#]+/_git/(_optimized/)?[^/?#]+|[a-z0-9-]+\.visualstudio\.com/(DefaultCollection/)?[^/?#]+/_git/(_optimized/)?[^/?#]+)$') {
                    $url = $value
                } else {
                    throw 'Use a GitHub or Azure Repos HTTPS clone URL, or a separately configured local checkout.'
                }
                & git ls-remote --exit-code $url HEAD 2>$null | Out-Null
                if ($LASTEXITCODE) { return $false }
            }
            return $true
        }
        if (-not (Test-SelectedRepositoryAccess)) {
            throw 'Git could not read a selected repository. Verify Git Credential Manager and repository access; unattended callers must preauthorize each provider.'
        }
    }
    if ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'driver.py'))) {
        $driver = Join-Path $PSScriptRoot 'driver.py'
    } else {
        $temporary = Join-Path ([IO.Path]::GetTempPath()) ('ce-bootstrap-' + [guid]::NewGuid().ToString('N'))
        & git -c core.hooksPath=NUL init --quiet $temporary
        if ($LASTEXITCODE) { throw 'Could not create bootstrap workspace' }
        & git -C $temporary -c core.hooksPath=NUL fetch --quiet --depth 1 --no-tags https://github.com/ThomasMichon/copilot-extensions.git $BootstrapRevision
        if ($LASTEXITCODE) { throw 'Could not download bootstrap tools' }
        & git -C $temporary -c core.hooksPath=NUL checkout --quiet --detach FETCH_HEAD
        if ($LASTEXITCODE) { throw 'Could not materialize bootstrap tools' }
        $driver = Join-Path $temporary 'install\new-footprint\driver.py'
    }
    if (-not (Get-Command uv -CommandType Application -ErrorAction SilentlyContinue)) {
        throw 'uv was not found on PATH. Install uv (https://docs.astral.sh/uv/getting-started/installation/) and retry; bootstrap never uses a system Python.'
    }
    # Same Python minor as the repository .python-version pin; uv installs it when missing.
    & uv run --no-project --python 3.12 --managed-python python -I -B $driver @argsForDriver
    if ($LASTEXITCODE) { throw "New-footprint bootstrap exited $LASTEXITCODE" }
} finally {
    foreach ($key in $savedAuthEnvironment.Keys) {
        $value = $savedAuthEnvironment[$key]
        if ($null -eq $value) {
            Remove-Item -LiteralPath "Env:$key" -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($key, $value)
        }
    }
    if ($temporary -and (Test-Path -LiteralPath $temporary)) {
        Remove-Item -LiteralPath $temporary -Recurse -Force
    }
}
