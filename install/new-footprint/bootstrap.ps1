[CmdletBinding()]
param(
    [string]$Repo = $env:HARNESS_REPO,
    [string]$KnowledgeRepo = $env:KNOWLEDGE_REPO,
    [string]$PromotedFootprint = $env:COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT,
    [string]$SrcRoot = (Join-Path $HOME 'src'),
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

$argsForDriver = @('--root', $Root, '--srcroot', $SrcRoot)
if ($Repo) { $argsForDriver += @('--repo', $Repo) }
if ($KnowledgeRepo) { $argsForDriver += @('--knowledge-repo', $KnowledgeRepo) }
if ($PromotedFootprint) { $argsForDriver += @('--promoted-footprint', $PromotedFootprint) }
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
    if (-not $ClearTrial) {
        $headless = $env:SSH_CONNECTION -or $env:SSH_CLIENT -or $env:SSH_TTY -or
            $env:COPILOT_AGENT_SESSION_ID -or [Console]::IsInputRedirected -or
            [Console]::IsOutputRedirected -or -not [Environment]::UserInteractive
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
                } elseif ($value -match '^https://(github\.com/[^/?#]+/[^/?#]+|dev\.azure\.com/[^/?#]+/[^/?#]+/_git/[^/?#]+|[a-z0-9-]+\.visualstudio\.com/[^/?#]+/_git/[^/?#]+)$') {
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
    & uv run --no-project --python 3.11 --managed-python python -I -B $driver @argsForDriver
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
