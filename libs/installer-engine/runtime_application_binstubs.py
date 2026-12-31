"""Two-layer application launchers; installation and service policy stay app-owned."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
from pathlib import Path, PurePath, PureWindowsPath

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_ENVIRONMENT = re.compile(r"[A-Z][A-Z0-9_]*")
_CLEAR = (
    "UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC", "UV_NO_PROJECT",
    "UV_WORKING_DIR", "UV_FROZEN", "UV_NO_CACHE", "UV_LINK_MODE",
    "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
    "PYTHONPYCACHEPREFIX", "__PYVENV_LAUNCHER__",
    "UV_PYTHON", "UV_PYTHON_PREFERENCE", "UV_MANAGED_PYTHON", "UV_NO_MANAGED_PYTHON",
)
_FLAGS = "run --locked --no-dev --no-editable --link-mode hardlink"
_PS_LEGACY_ARGUMENTS = r"""} else {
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
"""
_PS_UV_RESOLVE = r"""$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1 -ExpandProperty Source
if (-not $uv) {
    [Console]::Error.WriteLine('uv is unavailable; prepare the command prerequisites before launch.')
    exit 127
}
"""
_PS_SLOT_PYCACHE = r"""$pycache = ''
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
"""
_CMD_SLOT_PYCACHE = (
    'set "_PYCACHE="\r\n'
    'for %%I in ("%SLOT%\\..") do set "_SLOT_PARENT=%%~nxI"\r\n'
    'if /I not "%_SLOT_PARENT%"=="versions" goto pycache_done\r\n'
    'for %%I in ("%SLOT%") do set "_SLOT_VER=%%~nxI"\r\n'
    'for %%I in ("%SLOT%\\..\\..") do set "_CACHE_APP_ROOT=%%~fI"\r\n'
    'if "%_CACHE_APP_ROOT:~-1%"=="\\" set "_CACHE_APP_ROOT=%_CACHE_APP_ROOT:~0,-1%"\r\n'
    'if "%_CACHE_APP_ROOT:~0,4%"=="\\\\?\\" goto pycache_ext\r\n'
    'if "%_CACHE_APP_ROOT:~0,2%"=="\\\\" goto pycache_unc\r\n'
    'set "_PYCACHE=\\\\?\\%_CACHE_APP_ROOT%\\cache\\python\\%_SLOT_VER%"\r\n'
    'goto pycache_done\r\n'
    ':pycache_unc\r\n'
    'set "_PYCACHE=\\\\?\\UNC\\%_CACHE_APP_ROOT:~2%\\cache\\python\\%_SLOT_VER%"\r\n'
    'goto pycache_done\r\n'
    ':pycache_ext\r\n'
    'set "_PYCACHE=%_CACHE_APP_ROOT%\\cache\\python\\%_SLOT_VER%"\r\n'
    ':pycache_done\r\n'
    'set "_SLOT_PARENT="\r\n'
    'set "_SLOT_VER="\r\n'
    'set "_CACHE_APP_ROOT="\r\n'
)
_SH_SLOT_PYCACHE = (
    '_pycache=""\n'
    '_slot_parent=$(basename -- "$(dirname -- "$_slot_posix")")\n'
    'case "$_slot_parent" in\n'
    '    [Vv][Ee][Rr][Ss][Ii][Oo][Nn][Ss])\n'
    '        _slot_ver=$(basename -- "$_slot_posix")\n'
    '        _cache_root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit\n'
    '        _pycache="$_cache_root/cache/python/$_slot_ver"\n'
    '        ;;\n'
    'esac\n'
)
_SH_CYGPATH_PYCACHE = (
    '    if [ -n "$_pycache" ]; then\n'
    '        _pycache=$(cygpath -w "$_pycache") || exit\n'
    '        case "$_pycache" in\n'
    '            \\\\\\\\[?]\\\\*) ;;\n'
    '            \\\\\\\\*)\n'
    '                _p=${_pycache#?}; _p=${_p#?}\n'
    "                _pycache='\\\\?\\UNC\\'\"$_p\"\n"
    '                ;;\n'
    "            *) _pycache='\\\\?\\'\"$_pycache\" ;;\n"
    '        esac\n'
    '    fi\n'
)
_PS_UV_CACHE_GUARD = (
    "$slotNorm = $slot -replace '^\\\\\\\\\\?\\\\UNC\\\\', '\\\\' -replace '^\\\\\\\\\\?\\\\', ''\n"
    "$slotRoot = [IO.Path]::GetPathRoot([IO.Path]::GetFullPath($slotNorm))\n"
    "$cacheRoot = ''\n"
    "if ($env:UV_CACHE_DIR -and $env:UV_CACHE_DIR.Trim()) {\n"
    "    $cacheNorm = $env:UV_CACHE_DIR.Trim() -replace '^\\\\\\\\\\?\\\\UNC\\\\', '\\\\' -replace '^\\\\\\\\\\?\\\\', ''\n"
    "    try {\n"
    "        $baseDir = $PWD.ProviderPath\n"
    "        $resolvedCache = if ($cacheNorm -match '^[A-Za-z]:' -or $cacheNorm -match '^[\\\\/]{2}') {\n"
    "            [IO.Path]::GetFullPath($cacheNorm)\n"
    "        } elseif ($cacheNorm -match '^[\\\\/]') {\n"
    "            [IO.Path]::GetFullPath([IO.Path]::Combine([IO.Path]::GetPathRoot($baseDir), $cacheNorm.TrimStart('\\', '/')))\n"
    "        } else {\n"
    "            [IO.Path]::GetFullPath([IO.Path]::Combine($baseDir, $cacheNorm))\n"
    "        }\n"
    "        for ($hop = 0; $hop -lt 8; $hop++) {\n"
    "            $probe = $resolvedCache\n"
    "            $tail = ''\n"
    "            $rewritten = $false\n"
    "            while ($probe) {\n"
    "                if (Test-Path -LiteralPath $probe) {\n"
    "                    $item = Get-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue\n"
    "                    if ($item -and $item.LinkType -and $item.Target) {\n"
    "                        $linkTarget = [string](@($item.Target)[0]) -replace '^\\\\\\?\\?\\\\', '' -replace '^\\\\\\\\\\?\\\\UNC\\\\', '\\\\' -replace '^\\\\\\\\\\?\\\\', ''\n"
    "                        if ($linkTarget) {\n"
    "                            $baseTarget = if ($linkTarget -match '^[A-Za-z]:' -or $linkTarget -match '^[\\\\/]{2}') {\n"
    "                                [IO.Path]::GetFullPath($linkTarget)\n"
    "                            } else {\n"
    "                                [IO.Path]::GetFullPath([IO.Path]::Combine([IO.Path]::GetDirectoryName($probe), $linkTarget))\n"
    "                            }\n"
    "                            $resolvedCache = if ($tail) { [IO.Path]::Combine($baseTarget, $tail) } else { $baseTarget }\n"
    "                            $rewritten = $true\n"
    "                            break\n"
    "                        }\n"
    "                    }\n"
    "                }\n"
    "                $parent = [IO.Path]::GetDirectoryName($probe)\n"
    "                if (-not $parent -or $parent -eq $probe) { break }\n"
    "                $leaf = [IO.Path]::GetFileName($probe)\n"
    "                $tail = if ($tail) { [IO.Path]::Combine($leaf, $tail) } else { $leaf }\n"
    "                $probe = $parent\n"
    "            }\n"
    "            if (-not $rewritten) { break }\n"
    "        }\n"
    "        $cacheRoot = [IO.Path]::GetPathRoot($resolvedCache)\n"
    "    } catch { $cacheRoot = '' }\n"
    "}\n"
    "if (-not $env:UV_CACHE_DIR -or -not $env:UV_CACHE_DIR.Trim() -or ($slotRoot -match '^(?:[A-Za-z]:|\\\\\\\\)' -and (-not $cacheRoot -or ($cacheRoot -ine $slotRoot)))) {\n"
    "    $root = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($slot))\n"
    "    $env:UV_CACHE_DIR = [IO.Path]::Combine($root, 'cache', 'uv')\n"
    "}\n"
    "$env:UV_NO_CACHE = '0'\n"
)
_CMD_UV_CACHE_GUARD = (
    'for %%I in ("%SLOT%\\..\\..") do set "_APP_ROOT=%%~fI"\r\n'
    'for %%B in ("%SLOT%") do set "_SLOT_DRV=%%~dB"\r\n'
    'set "_UV_DRV="\r\n'
    'if defined UV_CACHE_DIR if "%UV_CACHE_DIR: =%"=="" set "UV_CACHE_DIR="\r\n'
    'if defined UV_CACHE_DIR for %%A in ("%UV_CACHE_DIR%") do set "_UV_DRV=%%~dA"\r\n'
    'if not defined UV_CACHE_DIR set "UV_CACHE_DIR=%_APP_ROOT%\\cache\\uv"\r\n'
    'if defined _UV_DRV if defined _SLOT_DRV if /I not "%_UV_DRV%"=="%_SLOT_DRV%" '
    'set "UV_CACHE_DIR=%_APP_ROOT%\\cache\\uv"\r\n'
    'set "UV_NO_CACHE=0"\r\n'
    'set "_APP_ROOT="\r\n'
    'set "_SLOT_DRV="\r\n'
    'set "_UV_DRV="\r\n'
)
PIPELINE_INPUT_CAPABILITY = "# launcher-capability: pipeline-input/v1"


def setup_binstubs() -> dict[str, str]:
    return {
        "setup.ps1": (
            "$ErrorActionPreference = 'Stop'\n"
            "& (Join-Path (Split-Path -Parent $PSScriptRoot) 'install.ps1') @args\n"
            "exit $LASTEXITCODE\n"
        ),
        "setup.cmd": '@echo off\r\n"%~dp0..\\install.cmd" %*\r\n',
        "setup.sh": (
            "#!/bin/sh\n"
            'slot=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd) || exit\n'
            'exec "$slot/install.sh" "$@"\n'
        ),
    }


def slot_binstubs(
    name: str, module: str, *, python_platform: str | None = None,
    python_request: str | None = None, source_project: bool = False,
    removal: bool = False,
) -> dict[str, str]:
    package, separator, attribute = module.partition(":")
    if (
        name == "install" or not _NAME.fullmatch(name) or not _MODULE.fullmatch(package)
        or (separator and not _MODULE.fullmatch(attribute))
    ):
        raise ValueError("application launchers require an ordinary name and Python module")
    if python_platform is not None and re.fullmatch(
        r"[a-z0-9_]+(?:-[a-z0-9_]+){1,4}", python_platform,
    ) is None:
        raise ValueError("application launchers require an ordinary Python platform")
    if python_request is not None and (
        python_platform is not None
        or re.fullmatch(r"cpython-[0-9]+\.[0-9]+\.[0-9]+-windows-(?:x86|x86_64|aarch64)-none",
                        python_request) is None
    ):
        raise ValueError("application launchers require one supported Python interpreter request")
    flags = _FLAGS + (f" --python-platform {python_platform}" if python_platform else "")
    if python_request is not None:
        flags += f" --python {python_request}"
    external_flags = "run --no-project --no-sync --managed-python --no-python-downloads"
    if python_request is not None:
        external_flags += f" --python {python_request}"
    install_flags = flags + " --managed-python"
    app_uv_flags = flags + " --managed-python --no-sync --no-python-downloads"
    result = {}


    ps_install_prepare = cmd_install_prepare = sh_install_prepare = ""
    if source_project:
        ps_install_prepare = (
            "if (-not (Test-Path -LiteralPath (Join-Path $slot 'uv.lock'))) {\n"
            "    & $uv lock --managed-python --project $slot\n"
            "    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
            "}\n"
        )
        cmd_install_prepare = (
            'if exist "%SLOT%\\uv.lock" goto source_lock_ready\r\n'
            'uv lock --managed-python --project "%SLOT%"\r\n'
            "if errorlevel 1 exit /b %errorlevel%\r\n"
            ":source_lock_ready\r\n"
        )
        sh_install_prepare = (
            'if [ ! -f "$slot/uv.lock" ]; then\n'
            '    "$installer_uv" lock --managed-python --project "$slot" || exit\n'
            "fi\n"
        )
    result["install.ps1"] = (
        "$ErrorActionPreference = 'Stop'\n"
        "$slot = $PSScriptRoot\n"
        "foreach ($key in @(" + ",".join("'" + key + "'" for key in _CLEAR) + ")) {\n"
        '    Remove-Item "Env:$key" -ErrorAction SilentlyContinue\n'
        "}\n"
        + _PS_UV_CACHE_GUARD
        + "$forwarded = @($args)\n"
        "if (Get-Variable PSNativeCommandArgumentPassing -ErrorAction SilentlyContinue) {\n"
        "    $PSNativeCommandArgumentPassing = 'Standard'\n"
        + _PS_LEGACY_ARGUMENTS
        + _PS_UV_RESOLVE
        + ps_install_prepare
        + _PS_SLOT_PYCACHE
        + "if ($pycache) { $env:PYTHONPYCACHEPREFIX = $pycache }\n"
        + "$compileArgs = @(if (([IO.Path]::DirectorySeparatorChar -ne [char]'\\' -or $slot.Length -lt 220) -and -not (Test-Path (Join-Path $slot '.venv\\pyvenv.cfg'))) { '--compile-bytecode' })\n"
        + "$ErrorActionPreference = 'Continue'\n"
        + PIPELINE_INPUT_CAPABILITY + "\n"
        "if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
        "    $OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        f"    (Get-Variable input -ValueOnly) | & $uv {install_flags} @compileArgs --project $slot python -I -X utf8 -B (Join-Path $slot 'install.py') @forwarded\n"
        "} else {\n"
        f"    & $uv {install_flags} @compileArgs --project $slot python -I -X utf8 -B (Join-Path $slot 'install.py') @forwarded\n"
        "}\n"
        "exit $LASTEXITCODE\n"
    )
    result["install.cmd"] = (
        "@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n"
        'for %%I in ("%~dp0.") do set "SLOT=%%~fI"\r\n'
        + "".join(f'set "{key}="\r\n' for key in _CLEAR)
        + _CMD_UV_CACHE_GUARD
        + _CMD_SLOT_PYCACHE
        + 'if defined _PYCACHE set "PYTHONPYCACHEPREFIX=%_PYCACHE%"\r\n'
        'set "_PYCACHE="\r\n'
        'set "_COMPILE_ARG="\r\n'
        'if "%SLOT:~219,1%"=="" if not exist "%SLOT%\\.venv\\pyvenv.cfg" set "_COMPILE_ARG=--compile-bytecode"\r\n'
        + cmd_install_prepare
        + f'uv {install_flags} %_COMPILE_ARG% --project "%SLOT%" python -I -X utf8 -B "%SLOT%\\install.py" %*\r\n'
        + "exit /b %errorlevel%\r\n"
    )
    install_shell = (
        "#!/bin/sh\n"
        "# installer-uv-selection: absolute/v1\n"
        'installer_uv="${COPILOT_INSTALLER_UV:-uv}"\n'
        'slot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit\n'
        "unset " + " ".join(_CLEAR) + "\n"
        '_uv_cache_defaulted=""\n'
        'if [ -z "${UV_CACHE_DIR:-}" ]; then\n'
        '    root=$(CDPATH= cd -- "$slot/../.." && pwd) || exit\n'
        '    UV_CACHE_DIR="$root/cache/uv"\n'
        '    _uv_cache_defaulted=1\n'
        "fi\n"
        '_slot_posix="$slot"\n'
        '_compile_arg=--compile-bytecode\n'
        'if [ -f "$_slot_posix/.venv/pyvenv.cfg" ]; then _compile_arg=""; fi\n'
        + _SH_SLOT_PYCACHE +
        "if command -v cygpath >/dev/null 2>&1; then\n"
        '    slot=$(cygpath -w "$slot") || exit\n'
        '    if [ "${#slot}" -ge 220 ]; then _compile_arg=""; fi\n'
        '    _cache_abs=$(cygpath -wa "$UV_CACHE_DIR") || exit\n'
        '    UV_CACHE_DIR=$(cygpath -w "$UV_CACHE_DIR") || exit\n'
        + _SH_CYGPATH_PYCACHE +
        '    _s="$slot"\n'
        '    case "$_s" in\n'
        '        \\\\\\\\[?]\\\\[Uu][Nn][Cc]\\\\*) _s="\\\\${_s#\\\\\\\\[?]\\\\[Uu][Nn][Cc]}" ;;\n'
        '        \\\\\\\\[?]\\\\*) _s="${_s#\\\\\\\\[?]\\\\}" ;;\n'
        '    esac\n'
        '    _c="$_cache_abs"\n'
        '    case "$_c" in\n'
        '        \\\\\\\\[?]\\\\[Uu][Nn][Cc]\\\\*) _c="\\\\${_c#\\\\\\\\[?]\\\\[Uu][Nn][Cc]}" ;;\n'
        '        \\\\\\\\[?]\\\\*) _c="${_c#\\\\\\\\[?]\\\\}" ;;\n'
        '    esac\n'
        '    _override_cache=""\n'
        '    case "$_s" in\n'
        '        [A-Za-z]:*)\n'
        '            case "$_c" in\n'
        '                [A-Za-z]:*)\n'
        '                    case "${_s%%:*}:${_c%%:*}" in\n'
        '                        [Aa]:[Aa]|[Bb]:[Bb]|[Cc]:[Cc]|[Dd]:[Dd]|[Ee]:[Ee]|[Ff]:[Ff]|[Gg]:[Gg]|[Hh]:[Hh]|[Ii]:[Ii]|[Jj]:[Jj]|[Kk]:[Kk]|[Ll]:[Ll]|[Mm]:[Mm]|[Nn]:[Nn]|[Oo]:[Oo]|[Pp]:[Pp]|[Qq]:[Qq]|[Rr]:[Rr]|[Ss]:[Ss]|[Tt]:[Tt]|[Uu]:[Uu]|[Vv]:[Vv]|[Ww]:[Ww]|[Xx]:[Xx]|[Yy]:[Yy]|[Zz]:[Zz]) ;;\n'
        '                        *) _override_cache=1 ;;\n'
        '                    esac\n'
        '                    ;;\n'
        '                *) _override_cache=1 ;;\n'
        '            esac\n'
        '            ;;\n'
        '        \\\\\\\\*)\n'
        '            case "$_c" in\n'
        '                \\\\\\\\*)\n'
        '                    _sr="${_s#\\\\\\\\}"; _sh="${_sr%%\\\\*}"; _sr="${_sr#*\\\\}"; _ss="${_sr%%\\\\*}"\n'
        '                    _cr="${_c#\\\\\\\\}"; _ch="${_cr%%\\\\*}"; _cr="${_cr#*\\\\}"; _cs="${_cr%%\\\\*}"\n'
        '                    if [ "$(printf "%s\\%s" "$_sh" "$_ss" | tr "A-Z" "a-z")" != "$(printf "%s\\%s" "$_ch" "$_cs" | tr "A-Z" "a-z")" ]; then\n'
        '                        _override_cache=1\n'
        '                    fi\n'
        '                    ;;\n'
        '                *) _override_cache=1 ;;\n'
        '            esac\n'
        '            ;;\n'
        '    esac\n'
        '    if [ -n "$_override_cache" ]; then\n'
        '        root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit\n'
        '        UV_CACHE_DIR=$(cygpath -w "$root/cache/uv") || exit\n'
        '    fi\n'
        "else\n"
        '    if [ -z "$_uv_cache_defaulted" ]; then\n'
        '        _cp="$UV_CACHE_DIR"\n'
        '        case "$_cp" in\n'
        '            *[![:space:]]*)\n'
        '                while [ ! -e "$_cp" ] && [ "$_cp" != "/" ] && [ "$_cp" != "." ]; do\n'
        '                    _next=$(dirname -- "$_cp")\n'
        '                    [ "$_next" = "$_cp" ] && break\n'
        '                    _cp="$_next"\n'
        '                done\n'
        '                _slot_dev=$(stat -L -c "%d" -- "$_slot_posix" 2>/dev/null || stat -L -f "%d" -- "$_slot_posix" 2>/dev/null || true)\n'
        '                _cache_dev=$(stat -L -c "%d" -- "$_cp" 2>/dev/null || stat -L -f "%d" -- "$_cp" 2>/dev/null || true)\n'
        '                if [ -z "$_slot_dev" ] || [ -z "$_cache_dev" ] || [ "$_slot_dev" != "$_cache_dev" ]; then\n'
        '                    root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit\n'
        '                    UV_CACHE_DIR="$root/cache/uv"\n'
        '                fi\n'
        '                ;;\n'
        '            *)\n'
        '                root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit\n'
        '                UV_CACHE_DIR="$root/cache/uv"\n'
        '                ;;\n'
        '        esac\n'
        '    fi\n'
        "fi\n"
        "UV_NO_CACHE=0\n"
        "export UV_CACHE_DIR UV_NO_CACHE\n"
        'if [ -n "$_pycache" ]; then\n'
        '    PYTHONPYCACHEPREFIX="$_pycache"\n'
        '    export PYTHONPYCACHEPREFIX\n'
        'fi\n'
        + sh_install_prepare
        + f'exec "$installer_uv" {install_flags} '
        + '${_compile_arg:+"$_compile_arg"} '
        + '--project "$slot" python -I -X utf8 -B "$slot/install.py" "$@"\n'
    )
    result["install.sh"] = install_shell
    result["install"] = install_shell

    script = name + ".py"
    ps_app_target = f"-m {module}" if not separator else f"(Join-Path $slot '{script}')"
    cmd_app_target = f"-m {module}" if not separator else f'"%SLOT%\\{script}"'
    sh_app_target = f"-m {module}" if not separator else f'"$slot/{script}"'

    ps_removal = cmd_removal = cmd_removal_body = sh_removal = ""
    if removal:
        ps_removal = (
            "if ($args.Count -gt 0 -and $args[0] -ceq 'uninstall') {\n"
            + "".join("    " + line + "\n" for line in _PS_UV_RESOLVE.splitlines())
            + "    $ErrorActionPreference = 'Continue'\n"
            f"    & $uv {external_flags} python -I -X utf8 -B (Join-Path $slot 'install.py') @forwarded\n"
            "    exit $LASTEXITCODE\n"
            "}\n"
        )
        cmd_removal = 'if "%~1"=="uninstall" goto application_uninstall\r\n'
        cmd_removal_body = (
            ":application_uninstall\r\n"
            f'uv {external_flags} python -I -X utf8 -B "%SLOT%\\install.py" %*\r\n'
            "exit /b %errorlevel%\r\n"
        )
        sh_removal = (
            'if [ "${1:-}" = uninstall ]; then\n'
            '    if command -v cygpath >/dev/null 2>&1; then\n'
            '        slot=$(cygpath -w "$slot") || exit\n'
            '    fi\n'
            f'    exec uv {external_flags} python -I -X utf8 -B "$slot/install.py" "$@"\n'
            "fi\n"
        )
    ps_prepare = (
        "foreach ($file in @('uv.lock', '.venv/pyvenv.cfg')) {\n"
        "    if (-not (Test-Path -LiteralPath (Join-Path $slot $file) -PathType Leaf)) {\n"
        "        throw ('Application is not staged; run the installer with --stage: ' + (Join-Path $slot 'install.ps1'))\n"
        "    }\n"
        "}\n"
        "$python = Join-Path $slot '.venv/Scripts/python.exe'\n"
        "if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {\n"
        "    $python = Join-Path $slot '.venv/bin/python'\n"
        "}\n"
        "if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {\n"
        "    throw ('Application is not staged; run the installer with --stage: ' + (Join-Path $slot 'install.ps1'))\n"
        "}\n"
    )
    cmd_prepare = (
        "for %%F in (uv.lock .venv\\pyvenv.cfg .venv\\Scripts\\python.exe) do (\r\n"
        '    if not exist "%SLOT%\\%%F" (\r\n'
        '        >&2 echo Application is not staged; run the installer with --stage: "%SLOT%\\install.cmd"\r\n'
        "        exit /b 1\r\n    )\r\n)\r\n"
    )
    sh_preflight = (
        'if [ ! -f "$slot/uv.lock" ] || [ ! -f "$slot/.venv/pyvenv.cfg" ] || {\n'
        '    [ ! -f "$slot/.venv/bin/python" ] && [ ! -f "$slot/.venv/Scripts/python.exe" ];\n'
        "}; then\n"
        "    printf 'Application is not staged; run the installer with --stage: %s\\n' \"$slot/install.sh\" >&2\n"
        "    exit 1\nfi\n"
    )
    result[name + ".ps1"] = (
        "$ErrorActionPreference = 'Stop'\n"
        "$slot = $PSScriptRoot\n"
        "foreach ($key in @(" + ",".join("'" + key + "'" for key in _CLEAR) + ")) {\n"
        '    Remove-Item "Env:$key" -ErrorAction SilentlyContinue\n'
        "}\n"
        "$forwarded = @($args)\n"
        "if (Get-Variable PSNativeCommandArgumentPassing -ErrorAction SilentlyContinue) {\n"
        "    $PSNativeCommandArgumentPassing = 'Standard'\n"
        + _PS_LEGACY_ARGUMENTS
        + ps_removal + ps_prepare
        + _PS_SLOT_PYCACHE
        + "$cacheArgs = @(if ($pycache) { '-X'; \"pycache_prefix=$pycache\" } else { '-B' })\n"
        # Windows PowerShell Process.Start still enforces MAX_PATH.
        + "if ([IO.Path]::DirectorySeparatorChar -eq [char]'\\' -and $python.Length -ge 250) {\n"
        + "".join("    " + line + "\n" for line in _PS_UV_RESOLVE.splitlines())
        + "    $ErrorActionPreference = 'Continue'\n"
        + "    if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
        + "        $OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        + f"        (Get-Variable input -ValueOnly) | & $uv {app_uv_flags} --project $slot python -I -X utf8 @cacheArgs {ps_app_target} @forwarded\n"
        + "    } else {\n"
        + f"        & $uv {app_uv_flags} --project $slot python -I -X utf8 @cacheArgs {ps_app_target} @forwarded\n"
        + "    }\n"
        + "    exit $LASTEXITCODE\n"
        + "}\n"
        + "$global:LASTEXITCODE = 1\n"
        + "$ErrorActionPreference = 'Continue'\n"
        + PIPELINE_INPUT_CAPABILITY + "\n"
        "if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
        "    $OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        f"    (Get-Variable input -ValueOnly) | & $python -I -X utf8 @cacheArgs {ps_app_target} @forwarded\n"
        "} else {\n"
        f"    & $python -I -X utf8 @cacheArgs {ps_app_target} @forwarded\n"
        "}\n"
        "exit $LASTEXITCODE\n"
    )
    result[name + ".cmd"] = (
        "@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n"
        'for %%I in ("%~dp0.") do set "SLOT=%%~fI"\r\n'
        + "".join(f'set "{key}="\r\n' for key in _CLEAR)
        + cmd_removal + cmd_prepare
        + _CMD_SLOT_PYCACHE
        + 'if not defined _PYCACHE goto run_no_cache\r\n'
        + f'"%SLOT%\\.venv\\Scripts\\python.exe" -I -X utf8 -X "pycache_prefix=%_PYCACHE%" {cmd_app_target} %*\r\n'
        + "exit /b %errorlevel%\r\n"
        + ":run_no_cache\r\n"
        + f'"%SLOT%\\.venv\\Scripts\\python.exe" -I -X utf8 -B {cmd_app_target} %*\r\n'
        + "exit /b %errorlevel%\r\n"
        + cmd_removal_body
    )
    app_shell = (
        "#!/bin/sh\n"
        'slot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit\n'
        "unset " + " ".join(_CLEAR) + "\n"
        + sh_removal + sh_preflight +
        '_slot_posix="$slot"\n'
        '_python="$_slot_posix/.venv/bin/python"\n'
        'if [ ! -f "$_python" ]; then\n'
        '    _python="$_slot_posix/.venv/Scripts/python.exe"\n'
        'fi\n'
        + _SH_SLOT_PYCACHE +
        "if command -v cygpath >/dev/null 2>&1; then\n"
        '    slot=$(cygpath -w "$slot") || exit\n'
        + _SH_CYGPATH_PYCACHE +
        "fi\n"
        'if [ -n "$_pycache" ]; then\n'
        f'    exec "$_python" -I -X utf8 -X "pycache_prefix=$_pycache" {sh_app_target} "$@"\n'
        'fi\n'
        f'exec "$_python" -I -X utf8 -B {sh_app_target} "$@"\n'
    )
    result[name + ".sh"] = app_shell
    result[name] = app_shell
    if separator:
        result[name + ".py"] = (
            "import importlib, sys\n"
            f"sys.argv[0] = {name!r}\n"
            f"command = importlib.import_module({package!r})\n"
            f"for part in {attribute!r}.split('.'):\n"
            "    command = getattr(command, part)\n"
            "raise SystemExit(command())\n"
        )
    return result


def _launcher_root(root: Path) -> Path:
    value = str(root)
    if value.startswith("\\\\?\\"):
        ordinary = value[4:]
        if ordinary[:4].casefold() == "unc\\":
            candidate = "\\\\" + ordinary[4:]
            components = ordinary[4:].split("\\")
            if len(components) < 2 or not all(components[:2]):
                return root
        elif re.match(r"[A-Za-z]:\\", ordinary):
            candidate = ordinary
            components = ordinary[3:].split("\\")
        else:
            return root
        if components[-1] == "":
            components.pop()
        for component in components:
            if (
                not component or component in {".", ".."} or component.endswith((".", " "))
                or re.search(r'[<>:"/|?*\x00-\x1f]', component)
                or re.fullmatch(
                    r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9\u00b9\u00b2\u00b3]"
                    r"|LPT[1-9\u00b9\u00b2\u00b3])(?:[ .].*)?",
                    component, re.IGNORECASE,
                )
            ):
                return root
        return Path(candidate)
    return root


_SUITE_APPS = ".copilot-extensions/apps/"


_SHELL_INHERITED_ROOT = r'''root="${@ENVIRONMENT@:-}"
pin=$root home=${HOME:-} user=${USERPROFILE:-}
if [ -n "$pin" ] && [ "${OS:-}" = Windows_NT ]; then
    for profile in "$home" "$user"; do
        [ -n "$profile" ] || continue
        case "$profile" in *[\\/]) profile=${profile%?} ;; esac
        case "$root" in
        "$profile"[\\/]@ANY_DIRECTORY@|"$profile"[\\/]@ANY_DIRECTORY@[\\/]|"$profile"[\\/]@ANY_APPS@*) pin= ;;
        esac
    done
    case "$pin" in
    *[\\/]@ANY_DIRECTORY@|*[\\/]@ANY_DIRECTORY@[\\/]|*[\\/]@ANY_APPS@*)
        nl='
'
        pin=$(printf '%s\n%s\n%s\n.' "$pin" "$home" "$user" | tr '\\A-Z' '/a-z')
        home=${pin#*"$nl"}
        user=${home#*"$nl"}
        pin=${pin%%"$nl"*} home=${home%%"$nl"*} user=${user%%"$nl"*} ;;
    *) home= user= ;;
    esac
fi
for profile in "$home" "$user"; do
    [ -n "$pin" ] && [ -n "$profile" ] || continue
    profile=${profile%/}
    case "$pin" in
    "$profile/@DIRECTORY@"|"$profile/@DIRECTORY@/"|"$profile/@APPS@"*) pin= ;;
    esac
done
[ -n "$pin" ] || root=
[ -n "$root" ] || root=@ROOT@
'''


def _any_case_pattern(path: str) -> str:
    return "".join(
        "[\\\\/]" if character == "/" else
        f"[{character}{character.upper()}]" if character.isalpha() else character
        for character in path
    )


_POWERSHELL_INHERITED_ROOT = r'''$root = $env:@ENVIRONMENT@
if ($root) {
    $windowsPaths = [IO.Path]::DirectorySeparatorChar -eq [char]'\'
    $comparison = if ($windowsPaths) { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
    $inherited = $root
    if ($windowsPaths) { $inherited = $inherited.Replace('\', '/') }
    $inherited = $inherited.TrimEnd('/')
    foreach ($profileRoot in @($env:USERPROFILE, $env:HOME)) {
        if (-not $profileRoot) { continue }
        if ($windowsPaths) { $profileRoot = $profileRoot.Replace('\', '/') }
        $profileRoot = $profileRoot.TrimEnd('/')
        if ([string]::Equals($inherited, "$profileRoot/@DIRECTORY@", $comparison) -or
            $inherited.StartsWith("$profileRoot/@APPS@", $comparison)) { $root = $null }
    }
}
if (-not $root) { $root = @ROOT@ }
'''


def _inherited_shell_root(root_environment: str, default_directory: str, root: Path) -> str:
    return (
        _SHELL_INHERITED_ROOT.replace("@ENVIRONMENT@", root_environment)
        .replace("@ANY_DIRECTORY@", _any_case_pattern(default_directory))
        .replace("@ANY_APPS@", _any_case_pattern(_SUITE_APPS))
        .replace("@DIRECTORY@", default_directory).replace("@APPS@", _SUITE_APPS)
        .replace("@ROOT@", shlex.quote(str(root)))
    )


def _inherited_powershell_root(root_environment: str, default_directory: str, root: Path) -> str:
    return (
        _POWERSHELL_INHERITED_ROOT.replace("@ENVIRONMENT@", root_environment)
        .replace("@DIRECTORY@", default_directory).replace("@APPS@", _SUITE_APPS)
        .replace("@ROOT@", "'" + str(root).replace("'", "''") + "'")
    )


def _inherited_cmd_root(root_environment: str, default_directory: str, cmd_root: str) -> str:
    legacy = "%USERPROFILE%\\" + default_directory.replace("/", "\\")
    apps = _SUITE_APPS.replace("/", "\\")
    guard = f"if defined {root_environment}"
    return (
        f'{guard} set "INHERITED_PIN=%{root_environment}:/=\\%"\r\n'
        f'{guard} if /I "%INHERITED_PIN%"=="{legacy}" set "{root_environment}="\r\n'
        f'{guard} if /I "%INHERITED_PIN%"=="{legacy}\\" set "{root_environment}="\r\n'
        f'{guard} set "INHERITED_TAIL=%INHERITED_PIN:*\\{apps}=%"\r\n'
        f'{guard} if /I "%USERPROFILE%\\{apps}%INHERITED_TAIL%"=="%INHERITED_PIN%" '
        f'set "{root_environment}="\r\n'
        f'if not defined {root_environment} set "{root_environment}={cmd_root}"\r\n'
    )


_GLOBAL_SLOT_SELECTION = r'''

def _selected_application_leaf(root: Path, command: str) -> str:
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Application root must be absolute")
    for path in (*reversed(root.parents), root, root / "versions"):
        if not _short_runtime_ordinary(_short_runtime_native(path).lstat(), stat.S_IFDIR):
            raise ValueError("Application selection requires ordinary directories")
    selector = _short_runtime_native(root / "current-version")
    before = selector.lstat()
    if not _short_runtime_ordinary(before, stat.S_IFREG):
        raise ValueError("Application selector is not an ordinary file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(selector, flags), "rb") as stream:
        actual = os.fstat(stream.fileno())
        if _short_runtime_stamp(before) != _short_runtime_stamp(actual):
            raise ValueError("Application selector changed before read")
        raw = stream.read(257)
        if (
            _short_runtime_stamp(actual) != _short_runtime_stamp(os.fstat(stream.fileno()))
            or _short_runtime_stamp(actual) != _short_runtime_stamp(selector.lstat())
        ):
            raise ValueError("Application selector changed during read")
    version = raw.decode("ascii").rstrip("\r\n")
    if len(raw) > 256 or not re.fullmatch(r"[0-9][A-Za-z0-9._+-]{0,127}", version) or version.endswith("."):
        raise ValueError("Invalid current application version")
    versions = root / "versions"
    slot = find_short_runtime_slot(versions, version) or versions / version
    if not _short_runtime_ordinary(_short_runtime_native(slot).lstat(), stat.S_IFDIR):
        raise ValueError("Selected application slot is not an ordinary directory")
    if not re.fullmatch(r"(?:[a-z0-9]+(?:-[a-z0-9]+)*/)?[a-z0-9]+(?:-[a-z0-9]+)*\.(?:sh|ps1|cmd)", command):
        raise ValueError("Invalid selected application command")
    entry = slot / command
    if not _short_runtime_ordinary(_short_runtime_native(entry.parent).lstat(), stat.S_IFDIR):
        raise ValueError("Selected application command directory is not ordinary")
    if not _short_runtime_ordinary(_short_runtime_native(entry).lstat(), stat.S_IFREG):
        raise ValueError("Selected application command is not an ordinary file")
    return slot.name
'''


_GLOBAL_SLOT_SELECTOR = _GLOBAL_SLOT_SELECTION + r'''

if __name__ == "__main__":
    import sys

    try:
        if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
            raise ValueError("Application selection requires an isolated bootstrap")
        selected = _selected_application_leaf(Path(os.environ[sys.argv[1]]), sys.argv[2])
    except (OSError, ValueError, KeyError) as error:
        print(f"Application selection refused: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    print(selected)
'''


def vault_foreground_boot(ownership_reader: str) -> str:
    return ownership_reader.rstrip() + "\n" + _GLOBAL_SLOT_SELECTION + r'''
if __name__ == "__main__":
    import runpy
    import sys

    try:
        if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
            raise ValueError("Vault boot requires an isolated bootstrap")
        root = Path(__file__).parent
        selector = root.parent.parent / "install-footprint"
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(selector, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Vault boot footprint marker is not ordinary")
            footprint = stream.read(16).strip()
        if (root.name != "agent-vault" or root.parent.name != "apps"
                or root.parent.parent.name != ".copilot-extensions" or footprint != b"new"):
            raise ValueError("Vault boot requires the selected application footprint")
        leaf = _selected_application_leaf(root, "agent-vault.sh")
        slot = root / "versions" / leaf
        helper = slot / ".runtime-bootstrap/versioned_runtime.py"
        if helper.resolve(strict=True) != helper or not helper.is_file():
            raise ValueError("Vault boot completion owner is unavailable")
        runtime = runpy.run_path(str(helper))
        short = is_short_runtime_name(leaf)
        if not (runtime["_complete_at"](slot, read_short_runtime_version(slot))
                if short else runtime["is_complete"](root, leaf)):
            raise ValueError("Vault boot requires a completed selected application")
        python = slot / ".venv/bin/python"
        if python.resolve(strict=True) != python or not python.is_file() or not os.access(python, os.X_OK):
            raise ValueError("Vault boot requires its physical selected interpreter")
        for directory in (root / "run", root / "logs"):
            directory.mkdir(mode=0o700, exist_ok=True)
            owner = directory.lstat()
            if not stat.S_ISDIR(owner.st_mode) or owner.st_uid != os.getuid() or owner.st_mode & 0o022:
                raise ValueError("Vault boot requires owned runtime state directories")
        log = root / "logs/agent-vault-service.log"
        if os.path.lexists(log):
            info = log.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
                raise ValueError("Vault boot requires an owned ordinary log file")
        if _selected_application_leaf(root, "agent-vault.sh") != leaf:
            raise ValueError("Vault boot selection changed before launch")
        os.environ["AGENT_VAULT_HOME"] = str(root)
        os.execv(python, [str(python), "-I", "-B", "-m", "agent_vault.service",
                          "--foreground", "--persistent", *sys.argv[1:]])
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"Vault boot refused: {error}", file=sys.stderr)
        raise SystemExit(1) from None
'''


def pinned_vault_boot(root: Path, python: Path, body: str) -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None or not python.is_absolute() or python.is_relative_to(root) or Path(os.path.realpath(python, strict=True)) != python:
        raise ValueError("Vault boot interpreter must be a physical external executable")
    with os.fdopen(os.open(python, os.O_RDONLY | getattr(os, "O_NOFOLLOW") | getattr(os, "O_NONBLOCK")), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid not in (0, getuid())
                or before.st_mode & 0o022 or not 0 < before.st_size <= 64 << 20 or not os.access(python, os.X_OK)):
            raise ValueError("Vault boot interpreter is not a bounded owned executable")
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining and (chunk := stream.read(min(remaining, 65536))):
            digest.update(chunk)
            remaining -= len(chunk)
        def identity(row: os.stat_result) -> tuple[int, ...]:
            return row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns, row.st_ctime_ns, row.st_mode
        if remaining or identity(before) != identity(os.fstat(stream.fileno())) or identity(before) != identity(python.lstat()):
            raise ValueError("Vault boot interpreter changed while reading")
    return _VAULT_PIN + json.dumps([str(python), digest.hexdigest()]) + "\n" + body


_VAULT_PIN = "# Vault boot interpreter v1: "


def read_vault_boot_pin(root: Path, content: str, body: str) -> Path | None:
    line, _, code = content.partition("\n")
    if code == body and line.startswith(_VAULT_PIN):
        try:
            record = json.loads(line.removeprefix(_VAULT_PIN))
            if isinstance(record, list) and len(record) == 2 and isinstance(record[0], str) and isinstance(record[1], str):
                python = Path(record[0])
                return python if pinned_vault_boot(root, python, body) == content else None
        except (OSError, ValueError, RecursionError):
            pass
    return None


def _bootstrap_inside(bootstrap: PurePath, root: PurePath) -> bool:
    def native_key(path: PurePath) -> PurePath:
        text = str(path)
        if isinstance(path, PureWindowsPath) and not text.startswith("\\\\?\\"):
            return PureWindowsPath("\\\\?\\UNC\\" + text[2:] if text.startswith("\\\\") else "\\\\?\\" + text)
        return path

    return native_key(bootstrap).is_relative_to(native_key(root))


def _global_power(root_line: str, environment: str, command: str, *, before: str = "", inside: str = "") -> str:
    target = f"& (Join-Path $slot '{command}.ps1') @args"
    return (
        f"$ErrorActionPreference = 'Stop'\n{root_line}{before}$priorRoot = $env:{environment}\n"
        f"$env:{environment} = $root\ntry {{\n{inside}    if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {{\n"
        f"        (Get-Variable input -ValueOnly) | {target}\n    }} else {{\n        {target}\n"
        f"    }}\n}} finally {{\n    $env:{environment} = $priorRoot\n}}\nexit $LASTEXITCODE\n"
    )


def _native_gate(name: str, environment: str, root: Path | None) -> str:
    if root is None or name not in ("agent-bridge", "agent-dispatch"):
        return ""
    paths = list(Path(__file__).parent.glob(".venv/lib/python*/site-packages/zdd/native_passive_launcher.py"))
    if not paths:
        return ""
    source = paths[0].read_bytes()
    if len(paths) != 1 or hashlib.sha256(source).hexdigest() != "e9096aa608daba44e08ef47f02f938254071fd439602e28078971dd9d63e4ef1":
        raise ValueError("Unverified native passive launcher component")
    scope = globals().copy()
    exec(compile(source, str(paths[0]), "exec"), scope)
    return str(scope["render"](name, environment, str(root / ".native-passive")))


def _short_global_binstubs(
    name: str, root_environment: str, default_directory: str, root: Path,
    command: str, bootstrap: Path, ownership_reader: str,
) -> dict[str, str]:
    if not bootstrap.is_absolute() or ".." in bootstrap.parts or _bootstrap_inside(bootstrap, root):
        raise ValueError("Short application selection requires a fixed external bootstrap")
    bootstrap = bootstrap.resolve(strict=True)
    if (
        not bootstrap.is_file() or _bootstrap_inside(bootstrap, root.resolve(strict=True))
        or any(c in str(bootstrap) for c in '\r\n"%!')
    ):
        raise ValueError("Short application selection requires a fixed external bootstrap")
    helper = f"{name}-select-slot.py"
    ps_bootstrap = "'" + str(bootstrap).replace("'", "''") + "'"
    cmd_bootstrap = str(bootstrap)
    windows_command = command.replace("/", "\\")
    function = (
        "$selector = Join-Path $PSScriptRoot '" + helper + "'\n"
        f"    $selected = & {ps_bootstrap} -I -S -B $selector '{root_environment}' '{command}.ps1'\n"
        "    if ($LASTEXITCODE -ne 0 -or $selected -isnot [string] -or "
        "$selected -cnotmatch '^(?:~s-[0-9a-f]{24}|[0-9][A-Za-z0-9._+-]*)$') {\n"
        "        throw 'Application selection refused'\n"
        "    }\n"
        "    $slot = Join-Path (Join-Path $root 'versions') $selected\n"
    )
    shell = (
        "#!/bin/sh\n"
        + _inherited_shell_root(root_environment, default_directory, root) + _native_gate(name, root_environment, root)
        + 'selector_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit\n'
        'lookup_root=$root\n'
        f'lookup_helper="$selector_dir/{helper}"\n'
        f'bootstrap={shlex.quote(str(bootstrap))}\n'
        'if command -v cygpath >/dev/null 2>&1; then\n'
        '    lookup_root=$(cygpath -aw "$root") || exit\n'
        '    lookup_helper=$(cygpath -aw "$lookup_helper") || exit\n'
        '    bootstrap=$(cygpath -au "$bootstrap") || exit\n'
        'fi\n'
        f'selected=$({root_environment}="$lookup_root" "$bootstrap" '
        f'-I -S -B "$lookup_helper" {root_environment} {command}.sh) || exit\n'
        'case "$selected" in [0-9]*|~s-*) ;; *) exit 1;; esac\n'
        'case "$selected" in *[!0-9A-Za-z._+~-]*) exit 1;; esac\n'
        f'{root_environment}=$root\n'
        f'export {root_environment}\n'
        f'exec "$root/versions/$selected/{command}.sh" "$@"\n'
    )
    return {
        name: shell,
        name + ".sh": shell,
        name + ".ps1": _global_power(
            _inherited_powershell_root(root_environment, default_directory, root),
            root_environment, windows_command, inside="    " + function,
        ),
        name + ".cmd": (
            "@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n"
            + _inherited_cmd_root(root_environment, default_directory, str(root).replace("%", "%%"))
            + 'set "SELECTED="\r\n'
            'set "SELECTOR_EXTRA="\r\n'
            f'for /f "usebackq delims=" %%S in (`""{cmd_bootstrap}" -I -S -B "%~dp0{helper}" '
            f'{root_environment} {command}.cmd"`) do (\r\n'
            '    if defined SELECTED set "SELECTOR_EXTRA=1"\r\n'
            '    set "SELECTED=%%S"\r\n'
            ')\r\n'
            "if defined SELECTOR_EXTRA exit /b 1\r\n"
            "if not defined SELECTED exit /b 1\r\n"
            "setlocal EnableDelayedExpansion\r\n"
            'if "!SELECTED:~0,3!"=="~s-" (\r\n'
            '    if "!SELECTED:~26,1!"=="" exit /b 1\r\n'
            '    if not "!SELECTED:~27,1!"=="" exit /b 1\r\n'
            '    for /f "delims=0123456789abcdef" %%I in ("!SELECTED:~3!") do exit /b 1\r\n'
            ") else (\r\n"
            '    for /f "delims=0123456789" %%I in ("!SELECTED:~0,1!") do exit /b 1\r\n'
            '    for /f "delims=0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ._+-" '
            '%%I in ("!SELECTED!") do exit /b 1\r\n'
            ")\r\n"
            'for /f "delims=" %%I in ("!SELECTED!") do (\r\n'
            '    endlocal\r\n    set "SELECTED=%%I"\r\n)\r\n'
            f'"%{root_environment}%\\versions\\%SELECTED%\\{windows_command}.cmd" %*\r\n'
        ),
        helper: ownership_reader.rstrip() + "\n" + _GLOBAL_SLOT_SELECTOR,
    }


def global_binstubs(
    name: str, root_environment: str, default_directory: str, *, root: Path | None = None,
    slot_directory: str = "", short_selector: tuple[Path, str] | None = None,
) -> dict[str, str]:
    """Render global commands, preserving explicit root overrides."""
    if (
        not _NAME.fullmatch(name) or not _ENVIRONMENT.fullmatch(root_environment)
        or not re.fullmatch(r"\.[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)*", default_directory)
        or (slot_directory != "" and not _NAME.fullmatch(slot_directory))
    ):
        raise ValueError("global launchers require an ordinary app and root binding")
    command = f"{slot_directory}/{name}" if slot_directory else name
    windows_command = command.replace("/", "\\")
    root = _launcher_root(root) if root is not None else None
    if short_selector is not None:
        if root is None:
            raise ValueError("Short application selection requires its publication root")
        return _short_global_binstubs(name, root_environment, default_directory, root, command, *short_selector)
    if root is None:
        shell_root = f'root="${{{root_environment}:-$HOME/{default_directory}}}"\n'
        ps_root = (
            f"$root = if ($env:{root_environment}) {{ $env:{root_environment} }} "
            f"else {{ Join-Path $env:USERPROFILE '{default_directory}' }}\n"
        )
        cmd_root = (
            f'if not defined {root_environment} set "{root_environment}=%USERPROFILE%\\'
            + default_directory.replace("/", "\\") + '"\r\n'
        )
    else:
        shell_root = _inherited_shell_root(root_environment, default_directory, root)
        ps_root = _inherited_powershell_root(root_environment, default_directory, root)
        cmd_root = _inherited_cmd_root(root_environment, default_directory, str(root).replace("%", "%%"))
    shell = (
        "#!/bin/sh\n"
        + shell_root + _native_gate(name, root_environment, root) +
        'version=$(cat "$root/current-version") || exit\n'
        'case "$version" in [0-9]*) ;; *) '
        "echo 'Invalid current application version' >&2; exit 1;; esac\n"
        'case "$version" in ""|*[!0-9A-Za-z._+-]*) '
        "echo 'Invalid current application version' >&2; exit 1;; esac\n"
        f'{root_environment}=$root\n'
        f"export {root_environment}\n"
        f'exec "$root/versions/$version/{command}.sh" "$@"\n'
    )
    return {
        name: shell,
        name + ".sh": shell,
        name + ".ps1": _global_power(ps_root, root_environment, windows_command, before=(
            "$version = [IO.File]::ReadAllText((Join-Path $root 'current-version')).Trim()\n"
            "if ($version -notmatch '^[0-9][0-9A-Za-z._+-]*$') { throw 'Invalid current application version' }\n"
            "$slot = Join-Path (Join-Path $root 'versions') $version\n"
        )),
        name + ".cmd": (
            "@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n"
            + cmd_root +
            f'set "ROOT=%{root_environment}%"\r\n'
            'set "VERSION="\r\n'
            "for /L %%R in (1,1,4096) do (\r\n"
            '    (set /p "VERSION="<"%ROOT%\\current-version") 2>nul\r\n'
            "    if errorlevel 1 goto selector_final\r\n"
            "    if defined VERSION goto selector_read\r\n"
            ")\r\n"
            ":selector_final\r\n"
            'set /p "VERSION="<"%ROOT%\\current-version"\r\n'
            "if errorlevel 1 exit /b 1\r\n"
            ":selector_read\r\n"
            "setlocal EnableDelayedExpansion\r\n"
            'if "!VERSION!"=="" exit /b 1\r\n'
            'for /f "delims=0123456789" %%I in ("!VERSION:~0,1!") do exit /b 1\r\n'
            'for /f "delims=0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ._+-" '
            '%%I in ("!VERSION!") do exit /b 1\r\n'
            'for /f "delims=" %%I in ("!VERSION!") do (\r\n'
            '    endlocal\r\n    set "VERSION=%%I"\r\n)\r\n'
            f'"%ROOT%\\versions\\%VERSION%\\{windows_command}.cmd" %*\r\n'
        ),
    }


def write_slot_binstubs(slot: Path, name: str, module: str) -> None:
    launchers = slot_binstubs(name, module)
    for filename in launchers:
        path = slot / filename
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"application launcher already exists: {path}")
    for filename, text in launchers.items():
        path = slot / filename
        path.write_text(text, encoding="utf-8", newline="")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
