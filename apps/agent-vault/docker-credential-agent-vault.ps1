$ErrorActionPreference = 'Stop'
$slot = $PSScriptRoot
foreach ($key in @('UV_PROJECT','UV_PROJECT_ENVIRONMENT','UV_NO_SYNC','UV_NO_PROJECT','UV_WORKING_DIR','UV_FROZEN','UV_NO_CACHE','UV_LINK_MODE','PYTHONPATH','PYTHONHOME','VIRTUAL_ENV','PYTHONPYCACHEPREFIX','__PYVENV_LAUNCHER__','UV_PYTHON','UV_PYTHON_PREFERENCE','UV_MANAGED_PYTHON','UV_NO_MANAGED_PYTHON')) {
    Remove-Item "Env:$key" -ErrorAction SilentlyContinue
}
$forwarded = @($args)
if (Get-Variable PSNativeCommandArgumentPassing -ErrorAction SilentlyContinue) {
    $PSNativeCommandArgumentPassing = 'Standard'
} else {
    $quote = if ($PSVersionTable.PSVersion.Major -lt 6) { '$1$1""' } else { '$1$1\"' }
    $forwarded = @($args | ForEach-Object {
        if ($_ -and $_ -notmatch '[\s"]') { $_ }
        else { '"' + [regex]::Replace([regex]::Replace([string]$_, '(\\*)"', $quote), '(\\+)$', '$1$1') + '"' }
    })
}
# Keep a literal stop-parsing marker as data, including when arguments are splatted.
for ($index = 0; $index -lt $forwarded.Count; $index++) {
    if ($forwarded[$index] -ceq '--%') { $forwarded[$index] = [Text.StringBuilder]::new('--%') }
}
foreach ($file in @('uv.lock', '.venv/pyvenv.cfg')) {
    if (-not (Test-Path -LiteralPath (Join-Path $slot $file) -PathType Leaf)) {
        throw ('Application is not staged; run the installer with --stage: ' + (Join-Path $slot 'install.ps1'))
    }
}
$python = Join-Path $slot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = Join-Path $slot '.venv/bin/python'
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw ('Application is not staged; run the installer with --stage: ' + (Join-Path $slot 'install.ps1'))
}
$pycache = ''
try {
    $slotDir = [IO.Path]::GetDirectoryName($slot)
    if ($slotDir -and ([IO.Path]::GetFileName($slotDir) -ieq 'versions')) {
        $cacheRootDir = [IO.Path]::GetDirectoryName($slotDir)
        if ($cacheRootDir) {
            $candidate = [IO.Path]::Combine($cacheRootDir, 'cache', 'python', [IO.Path]::GetFileName($slot))
            if ([IO.Path]::DirectorySeparatorChar -eq [char]'\' -and -not $candidate.StartsWith('\\?\')) {
                $candidate = if ($candidate.StartsWith('\\')) { '\\?\UNC\' + $candidate.Substring(2) } else { '\\?\' + $candidate }
            }
            $pycache = $candidate
        }
    }
} catch { $pycache = '' }
$cacheArgs = @(if ($pycache) { '-X'; "pycache_prefix=$pycache" } else { '-B' })
if ([IO.Path]::DirectorySeparatorChar -eq [char]'\' -and $python.Length -ge 250) {
    $uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty Source
    if (-not $uv) {
        [Console]::Error.WriteLine('uv is unavailable; prepare the command prerequisites before launch.')
        exit 127
    }
    $ErrorActionPreference = 'Continue'
    if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {
        $OutputEncoding = [Text.UTF8Encoding]::new($false)
        (Get-Variable input -ValueOnly) | & $uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python --no-sync --no-python-downloads --project $slot python -I -X utf8 @cacheArgs (Join-Path $slot 'docker-credential-agent-vault.py') @forwarded
    } else {
        & $uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python --no-sync --no-python-downloads --project $slot python -I -X utf8 @cacheArgs (Join-Path $slot 'docker-credential-agent-vault.py') @forwarded
    }
    exit $LASTEXITCODE
}
$previousPath = $env:PATH
$env:PATH = (Split-Path -Parent $python) + [IO.Path]::PathSeparator + $env:PATH
$global:LASTEXITCODE = 1
$ErrorActionPreference = 'Continue'
# launcher-capability: pipeline-input/v1
try {
    if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {
        $OutputEncoding = [Text.UTF8Encoding]::new($false)
        (Get-Variable input -ValueOnly) | & $python -I -X utf8 @cacheArgs (Join-Path $slot 'docker-credential-agent-vault.py') @forwarded
    } else {
        & $python -I -X utf8 @cacheArgs (Join-Path $slot 'docker-credential-agent-vault.py') @forwarded
    }
} finally {
    $env:PATH = $previousPath
}
exit $LASTEXITCODE
