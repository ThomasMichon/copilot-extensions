$ErrorActionPreference = 'Stop'
$slot = $PSScriptRoot
foreach ($key in @('UV_PROJECT','UV_PROJECT_ENVIRONMENT','UV_NO_SYNC','UV_NO_PROJECT','UV_WORKING_DIR','UV_FROZEN','PYTHONPATH','PYTHONHOME','VIRTUAL_ENV','UV_PYTHON','UV_PYTHON_PREFERENCE','UV_MANAGED_PYTHON','UV_NO_MANAGED_PYTHON')) {
    Remove-Item "Env:$key" -ErrorAction SilentlyContinue
}
$slotNorm = $slot -replace '^\\\\\?\\UNC\\', '\\' -replace '^\\\\\?\\', ''
$slotRoot = [IO.Path]::GetPathRoot([IO.Path]::GetFullPath($slotNorm))
$cacheRoot = ''
if ($env:UV_CACHE_DIR) {
    $cacheNorm = $env:UV_CACHE_DIR -replace '^\\\\\?\\UNC\\', '\\' -replace '^\\\\\?\\', ''
    try {
        $baseDir = $PWD.ProviderPath
        $resolvedCache = if ($cacheNorm -match '^[A-Za-z]:' -or $cacheNorm -match '^[\\/]{2}') {
            [IO.Path]::GetFullPath($cacheNorm)
        } elseif ($cacheNorm -match '^[\\/]') {
            [IO.Path]::GetFullPath([IO.Path]::Combine([IO.Path]::GetPathRoot($baseDir), $cacheNorm.TrimStart('\', '/')))
        } else {
            [IO.Path]::GetFullPath([IO.Path]::Combine($baseDir, $cacheNorm))
        }
        $cacheRoot = [IO.Path]::GetPathRoot($resolvedCache)
    } catch { $cacheRoot = '' }
}
if (-not $env:UV_CACHE_DIR -or ($slotRoot -match '^(?:[A-Za-z]:|\\\\)' -and (-not $cacheRoot -or ($cacheRoot -ine $slotRoot)))) {
    $root = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($slot))
    $env:UV_CACHE_DIR = [IO.Path]::Combine($root, 'cache', 'uv')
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
# Resolve uv while errors still stop the launcher, so a missing command can
# never fall through to a relaxed native call that reports a stale status.
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1 -ExpandProperty Source
if (-not $uv) {
    [Console]::Error.WriteLine('uv is unavailable; prepare the command prerequisites before launch.')
    exit 127
}
foreach ($file in @('uv.lock', '.venv/pyvenv.cfg')) {
    if (-not (Test-Path -LiteralPath (Join-Path $slot $file) -PathType Leaf)) {
        throw ('Application is not staged; run the installer with --stage: ' + (Join-Path $slot 'install.ps1'))
    }
}
if (-not ((Test-Path -LiteralPath (Join-Path $slot '.venv/Scripts/python.exe') -PathType Leaf) -or
          (Test-Path -LiteralPath (Join-Path $slot '.venv/bin/python') -PathType Leaf))) {
    throw ('Application is not staged; run the installer with --stage: ' + (Join-Path $slot 'install.ps1'))
}
$ErrorActionPreference = 'Continue'
# launcher-capability: pipeline-input/v1
if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    (Get-Variable input -ValueOnly) | & $uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python --no-sync --no-python-downloads --project $slot python -I -X utf8 -B (Join-Path $slot 'agent-pull-requests-service.py') @forwarded
} else {
    & $uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python --no-sync --no-python-downloads --project $slot python -I -X utf8 -B (Join-Path $slot 'agent-pull-requests-service.py') @forwarded
}
exit $LASTEXITCODE
