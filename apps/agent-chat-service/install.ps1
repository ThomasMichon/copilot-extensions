$ErrorActionPreference = 'Stop'
$slot = $PSScriptRoot
foreach ($key in @('UV_PROJECT','UV_PROJECT_ENVIRONMENT','UV_NO_SYNC','UV_NO_PROJECT','UV_WORKING_DIR','UV_FROZEN','UV_NO_CACHE','UV_LINK_MODE','PYTHONPATH','PYTHONHOME','VIRTUAL_ENV','PYTHONPYCACHEPREFIX','__PYVENV_LAUNCHER__','UV_PYTHON','UV_PYTHON_PREFERENCE','UV_MANAGED_PYTHON','UV_NO_MANAGED_PYTHON')) {
    Remove-Item "Env:$key" -ErrorAction SilentlyContinue
}
$slotNorm = $slot -replace '^\\\\\?\\UNC\\', '\\' -replace '^\\\\\?\\', ''
$slotRoot = [IO.Path]::GetPathRoot([IO.Path]::GetFullPath($slotNorm))
$cacheRoot = ''
if ($env:UV_CACHE_DIR -and $env:UV_CACHE_DIR.Trim()) {
    $cacheNorm = $env:UV_CACHE_DIR.Trim() -replace '^\\\\\?\\UNC\\', '\\' -replace '^\\\\\?\\', ''
    try {
        $baseDir = $PWD.ProviderPath
        $resolvedCache = if ($cacheNorm -match '^[A-Za-z]:' -or $cacheNorm -match '^[\\/]{2}') {
            [IO.Path]::GetFullPath($cacheNorm)
        } elseif ($cacheNorm -match '^[\\/]') {
            [IO.Path]::GetFullPath([IO.Path]::Combine([IO.Path]::GetPathRoot($baseDir), $cacheNorm.TrimStart('\', '/')))
        } else {
            [IO.Path]::GetFullPath([IO.Path]::Combine($baseDir, $cacheNorm))
        }
        for ($hop = 0; $hop -lt 8; $hop++) {
            $probe = $resolvedCache
            $tail = ''
            $rewritten = $false
            while ($probe) {
                if (Test-Path -LiteralPath $probe) {
                    $item = Get-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue
                    if ($item -and $item.LinkType -and $item.Target) {
                        $linkTarget = [string](@($item.Target)[0]) -replace '^\\\?\?\\', '' -replace '^\\\\\?\\UNC\\', '\\' -replace '^\\\\\?\\', ''
                        if ($linkTarget) {
                            $baseTarget = if ($linkTarget -match '^[A-Za-z]:' -or $linkTarget -match '^[\\/]{2}') {
                                [IO.Path]::GetFullPath($linkTarget)
                            } else {
                                [IO.Path]::GetFullPath([IO.Path]::Combine([IO.Path]::GetDirectoryName($probe), $linkTarget))
                            }
                            $resolvedCache = if ($tail) { [IO.Path]::Combine($baseTarget, $tail) } else { $baseTarget }
                            $rewritten = $true
                            break
                        }
                    }
                }
                $parent = [IO.Path]::GetDirectoryName($probe)
                if (-not $parent -or $parent -eq $probe) { break }
                $leaf = [IO.Path]::GetFileName($probe)
                $tail = if ($tail) { [IO.Path]::Combine($leaf, $tail) } else { $leaf }
                $probe = $parent
            }
            if (-not $rewritten) { break }
        }
        $cacheRoot = [IO.Path]::GetPathRoot($resolvedCache)
    } catch { $cacheRoot = '' }
}
if (-not $env:UV_CACHE_DIR -or -not $env:UV_CACHE_DIR.Trim() -or ($slotRoot -match '^(?:[A-Za-z]:|\\\\)' -and (-not $cacheRoot -or ($cacheRoot -ine $slotRoot)))) {
    $root = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($slot))
    $env:UV_CACHE_DIR = [IO.Path]::Combine($root, 'cache', 'uv')
}
$env:UV_NO_CACHE = '0'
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
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1 -ExpandProperty Source
if (-not $uv) {
    [Console]::Error.WriteLine('uv is unavailable; prepare the command prerequisites before launch.')
    exit 127
}
if (-not (Test-Path -LiteralPath (Join-Path $slot 'uv.lock'))) {
    & $uv lock --managed-python --project $slot
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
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
if ($pycache) { $env:PYTHONPYCACHEPREFIX = $pycache }
$compileArgs = @(if (([IO.Path]::DirectorySeparatorChar -ne [char]'\' -or $slot.Length -lt 220) -and -not (Test-Path (Join-Path $slot '.venv\pyvenv.cfg'))) { '--compile-bytecode' })
$ErrorActionPreference = 'Continue'
# launcher-capability: pipeline-input/v1
if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    (Get-Variable input -ValueOnly) | & $uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python @compileArgs --project $slot python -I -X utf8 -B (Join-Path $slot 'install.py') @forwarded
} else {
    & $uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python @compileArgs --project $slot python -I -X utf8 -B (Join-Path $slot 'install.py') @forwarded
}
exit $LASTEXITCODE
