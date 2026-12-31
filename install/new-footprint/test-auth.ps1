$ErrorActionPreference = 'Stop'
function Test-BootstrapAuth {
$bootstrap = Join-Path $PSScriptRoot 'bootstrap.ps1'
$caller = Join-Path $PSScriptRoot 'invoke-ssh.ps1'
$env:SSH_CONNECTION = 'test'
$env:GIT_INDEX_FILE = 'foreign-index-fixture'
Remove-Item Env:GH_TOKEN, Env:GITHUB_TOKEN -ErrorAction SilentlyContinue
$global:calls = [Collections.Generic.List[string]]::new()
function gh {
    throw 'Git repository access must not require GitHub CLI'
}
function git {
    if ((Test-Path -LiteralPath 'Env:GIT_INDEX_FILE') -or
        (Test-Path -LiteralPath 'Env:GIT_CONFIG') -or
        (Test-Path -LiteralPath 'Env:GIT_DIR')) { throw 'Preflight inherited an unrelated git environment variable' }
    if ($args -notcontains 'ls-remote') { throw 'Unexpected Git mutation' }
    $global:calls.Add("git:$($args[-2])")
    $global:LASTEXITCODE = if ($global:allowRead) { 0 } else { 1 }
}
function uv { throw 'fixture: ready to install' }
try {
    & $bootstrap -Repo 'example/harness'
    throw 'Missing credential was accepted'
} catch {
    if ($_.Exception.Message -notlike 'Git could not read*') { throw }
}
$global:calls.Clear()
$global:allowRead = $true
$env:GH_TOKEN = 'fixture-value'
$prior = $env:GIT_CONFIG_PARAMETERS
try {
    & $bootstrap -Repo 'example/harness' -KnowledgeRepo 'https://dev.azure.com/example/project/_git/knowledge'
    throw 'Missing stage boundary'
} catch {
    if ($_.Exception.Message -ne 'fixture: ready to install') { throw }
}
$expected = @('git:https://github.com/example/harness.git', 'git:https://dev.azure.com/example/project/_git/knowledge')
if ($env:GIT_INDEX_FILE -ne 'foreign-index-fixture') { throw 'Caller index was not restored' }
if (($global:calls -join ';') -cne ($expected -join ';') -or
    [string]$env:GIT_CONFIG_PARAMETERS -cne [string]$prior) { throw 'Incorrect auth preflight' }
function ssh {
    $wire = @($input)
    if ($wire.Count -ne 1 -or $wire[0] -cne 'fixture-value' -or
        ($args -join ' ') -match 'fixture-value' -or $args -notcontains 'StrictHostKeyChecking=yes') {
        throw 'Credential not confined to verified SSH stdin'
    }
    $scriptText = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String(($args[-1] -split ' ')[-1]))
    if ($scriptText -notmatch "FromBase64String\('([A-Za-z0-9+/=]+)'\)") { throw 'Missing remote options' }
    $options = ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Matches[1])))
    if ($expectOptIn) {
        if ($options.ForceNewFootprint -ne $true) { throw 'Explicit target opt-in was not forwarded' }
    } elseif ($options.PSObject.Properties['ForceNewFootprint']) { throw 'Unexpected target opt-in' }
    $global:LASTEXITCODE = 0
}
$expectOptIn = $false
& $caller -Target fixture -TokenProvider { 'fixture-value' } -BootstrapRevision ('a' * 40) `
    -Repo example/harness -KnowledgeRepo example/knowledge -SrcRoot example -Root example -Stage
$expectOptIn = $true
& $caller -Target fixture -TokenProvider { 'fixture-value' } -BootstrapRevision ('a' * 40) `
    -Repo example/harness -KnowledgeRepo example/knowledge -SrcRoot example -Root example -Stage -ForceNewFootprint
}

$profileKey = if ([Environment]::OSVersion.Platform -eq 'Win32NT') { 'USERPROFILE' } else { 'HOME' }
$priorProfile = [Environment]::GetEnvironmentVariable($profileKey)
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('ce-auth-' + [guid]::NewGuid().ToString('N'))
$policyDir = Join-Path $fixture '.copilot-extensions'
$policy = Join-Path $policyDir 'install-footprint'
try {
    [IO.Directory]::CreateDirectory($policyDir) | Out-Null
    [IO.File]::WriteAllText($policy, "new`n", [Text.Encoding]::ASCII)
    [Environment]::SetEnvironmentVariable($profileKey, $fixture)
    Test-BootstrapAuth
} finally {
    if ($null -eq $priorProfile) {
        Remove-Item -LiteralPath "Env:$profileKey" -ErrorAction SilentlyContinue
    } else {
        [Environment]::SetEnvironmentVariable($profileKey, $priorProfile)
    }
    [IO.File]::Delete($policy)
    [IO.Directory]::Delete($policyDir)
    [IO.Directory]::Delete($fixture)
}
