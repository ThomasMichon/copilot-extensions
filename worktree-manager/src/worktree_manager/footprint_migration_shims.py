"""Gated, reversible compatibility shims in legacy-footprint locations.

When ``install-footprint`` is ``new``, sessions and hooks started before the
switch may still invoke legacy entry points (``~/.local/bin/<cmd>.*``,
``~/.<app>/versions/<v>/<cmd>.*``, ``~/.<app>/bin/<cmd>*``, or
``~/.agent-worktrees/bin/resolve-runtime.*``) or carry inherited legacy
``<APP>_ROOT`` / ``WORKTREE_MANAGER_ENGINE_ARGV`` environment pins.

Installing shims is gated on ``selector == "new"`` (never overwriting a live
legacy runtime) and supports an explicit opt-out (``--no-legacy-shims`` or
``COPILOT_FOOTPRINT_LEGACY_SHIMS=0``). Every overwritten file's original bytes
and mode are backed up under ``footprint-migration/legacy-shims-backups/`` and
indexed in ``footprint-migration/legacy-shims.json`` so re-application is
idempotent and ``--rollback`` restores the legacy footprint byte-for-byte.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Any

from . import application_footprints as footprints
from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_forwarding as forwarding
from . import footprint_migration_state as states

SHIM_MARKER = "copilot-extensions-legacy-shim: 1"
PIPELINE_INPUT_CAPABILITY = "# launcher-capability: pipeline-input/v1"
OPT_OUT_ENV = "COPILOT_FOOTPRINT_LEGACY_SHIMS"
_FALSY = frozenset({"0", "false", "no", "off"})
_APP_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_ROOT_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*(?:_ROOT|_HOME|_INSTALL_DIR)$")
_VERSION_REF_RE = re.compile(r"versions[/\\]([0-9A-Za-z][0-9A-Za-z._+-]*)")


def ledger_path(home: Path) -> Path:
    return states.journal_root(home) / "legacy-shims.json"


def backup_dir(home: Path) -> Path:
    return states.journal_root(home) / "legacy-shims-backups"


def shims_enabled(enabled: bool | None = None) -> bool:
    """Resolve whether legacy forwarding shims should be installed."""
    if enabled is not None:
        return enabled
    raw = os.environ.get(OPT_OUT_ENV, "").strip().lower()
    return raw not in _FALSY


def is_shim_bytes(data: bytes) -> bool:
    return SHIM_MARKER.encode("utf-8") in data[:512]


def _default_root_env(app: str) -> str:
    return f"{app.upper().replace('-', '_')}_ROOT"


def _declared_root_environment(home: Path, app: str, version: str) -> str:
    decl = states.suite_root(home) / "apps" / app / "versions" / version / "application.json"
    if decl.is_file() and not decl.is_symlink():
        try:
            data = json.loads(decl.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            env_name = data.get("root_environment")
            if isinstance(env_name, str) and _ROOT_ENV_RE.fullmatch(env_name):
                return env_name
    return _default_root_env(app)


def _root_env_names(app: str, root_env: str | None = None) -> tuple[str, ...]:
    prefix = app.upper().replace("-", "_")
    names = [f"{prefix}_ROOT", f"{prefix}_HOME", f"{prefix}_INSTALL_DIR"]
    if root_env and root_env not in names:
        names.insert(0, root_env)
    return tuple(names)


def _ps1_fence_guard(cmd: str) -> str:
    return (
        "$frontDoor = Join-Path (Join-Path (Join-Path $profileRoot '.local') 'bin') "
        f"'{cmd}.ps1'\n"
        "if ((Test-Path -LiteralPath $frontDoor -PathType Leaf) -and "
        "-not ((Get-Content -LiteralPath $frontDoor -Raw -ErrorAction SilentlyContinue) "
        f"-like '*{SHIM_MARKER}*')) {{\n"
        "    if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
        "        (Get-Variable input -ValueOnly) | & $frontDoor @args\n"
        "    } else {\n"
        "        & $frontDoor @args\n"
        "    }\n"
        "    exit $LASTEXITCODE\n"
        "}\n"
        "$migDir = Join-Path (Join-Path $profileRoot '.copilot-extensions') 'footprint-migration'\n"
        "$recFile = Join-Path $migDir 'recovery'\n"
        "if (Test-Path -LiteralPath $recFile -PathType Leaf) {\n"
        "    $selPath = Join-Path (Join-Path $profileRoot '.copilot-extensions') 'install-footprint'\n"
        "    $selVal = try { (Get-Content -LiteralPath $selPath -Raw -ErrorAction Stop).Trim() } catch { '' }\n"
        "    if ($selVal -ne 'new' -and $selVal -ne 'legacy') {\n"
        "        [Console]::Error.WriteLine('Footprint migration recovery hold is active; refusing legacy shim entry.')\n"
        "        exit 126\n"
        "    }\n"
        "}\n"
        "$fenceFile = Join-Path $migDir 'fence'\n"
        "if (Test-Path -LiteralPath $fenceFile -PathType Leaf) {\n"
        "    $fRaw = try { (Get-Content -LiteralPath $fenceFile -Raw -ErrorAction Stop).Trim() } catch { $null }\n"
        "    $fParts = if ($fRaw) { $fRaw -split '\\s+' } else { @() }\n"
        "    if ($fParts.Count -lt 3) {\n"
        "        [Console]::Error.WriteLine('Footprint migration write fence is active; refusing legacy shim entry.')\n"
        "        exit 126\n"
        "    }\n"
        "    $fOwner = [Environment]::GetEnvironmentVariable('COPILOT_FOOTPRINT_FENCE_OWNER')\n"
        "    if (-not $fOwner -or $fOwner -ne $fParts[2]) {\n"
        "        $fPid = 0; $fExp = 0.0\n"
        "        $fOk = [int]::TryParse($fParts[0], [ref]$fPid) -and "
        "[double]::TryParse($fParts[1], [Globalization.NumberStyles]::Float, "
        "[Globalization.CultureInfo]::InvariantCulture, [ref]$fExp)\n"
        "        $fNow = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()\n"
        "        if (-not $fOk -or ($fExp -gt $fNow -and (Get-Process -Id $fPid -ErrorAction SilentlyContinue))) {\n"
        "            [Console]::Error.WriteLine('Footprint migration write fence is active; refusing legacy shim entry.')\n"
        "            exit 126\n"
        "        }\n"
        "    }\n"
        "}\n"
    )


def _ps1_launcher_shim(app: str, cmd: str, root_env: str | None = None) -> str:
    declared = root_env or _default_root_env(app)
    envs = ", ".join(f"'{name}'" for name in _root_env_names(app, declared))
    fence_guard = _ps1_fence_guard(cmd) if app == "agent-worktrees" else ""
    return (
        f"# {SHIM_MARKER}\n"
        f"{PIPELINE_INPUT_CAPABILITY}\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$profileRoot = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }\n"
        f"$newRoot = Join-Path (Join-Path (Join-Path $profileRoot '.copilot-extensions') 'apps') '{app}'\n"
        f"$legacyRoot = Join-Path $profileRoot '.{app}'\n"
        "$legacyNorm = $legacyRoot.TrimEnd('\\', '/').Replace('/', '\\')\n"
        f"foreach ($envName in @({envs})) {{\n"
        "    $pin = [Environment]::GetEnvironmentVariable($envName)\n"
        "    if ($pin) {\n"
        "        $pinNorm = $pin.TrimEnd('\\', '/').Replace('/', '\\')\n"
        "        if ($pinNorm.Equals($legacyNorm, [StringComparison]::OrdinalIgnoreCase)) {\n"
        "            [Environment]::SetEnvironmentVariable($envName, $newRoot)\n"
        "        } elseif ($pinNorm.StartsWith($legacyNorm + '\\', [StringComparison]::OrdinalIgnoreCase)) {\n"
        "            $tail = $pinNorm.Substring($legacyNorm.Length)\n"
        "            [Environment]::SetEnvironmentVariable($envName, $newRoot + $tail)\n"
        "        }\n"
        "    }\n"
        "}\n"
        f"if (-not [Environment]::GetEnvironmentVariable('{declared}')) {{\n"
        f"    [Environment]::SetEnvironmentVariable('{declared}', $newRoot)\n"
        "}\n"
        "$engineArgv = [Environment]::GetEnvironmentVariable('WORKTREE_MANAGER_ENGINE_ARGV')\n"
        "if ($engineArgv -and ($engineArgv -imatch '(^|[\\\\/\"'' ])\\.agent-worktrees([\\\\/]|$)')) {\n"
        "    [Environment]::SetEnvironmentVariable('WORKTREE_MANAGER_ENGINE_ARGV', $null)\n"
        "}\n"
        f"{fence_guard}"
        "$verFile = Join-Path $newRoot 'current-version'\n"
        "if (-not (Test-Path -LiteralPath $verFile -PathType Leaf)) {\n"
        f"    throw \"Selected application '{app}' has no current-version at $verFile\"\n"
        "}\n"
        "$ver = (Get-Content -LiteralPath $verFile -Raw).Trim()\n"
        f"$target = Join-Path (Join-Path (Join-Path $newRoot 'versions') $ver) '{cmd}.ps1'\n"
        "if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {\n"
        "    throw \"Selected application launcher not found: $target\"\n"
        "}\n"
        "if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
        "    (Get-Variable input -ValueOnly) | & $target @args\n"
        "} else {\n"
        "    & $target @args\n"
        "}\n"
        "exit $LASTEXITCODE\n"
    )


def _sh_launcher_shim(app: str, cmd: str, root_env: str | None = None) -> str:
    declared = root_env or _default_root_env(app)
    remap_lines = "\n".join(
        f'case "${{{name}:-}}" in\n'
        f'    "$legacy_root"|"$legacy_root"/) export {name}="$new_root" ;;\n'
        f'    "$legacy_root"/*) export {name}="$new_root/${{{name}#"$legacy_root"/}}" ;;\n'
        "esac"
        for name in _root_env_names(app, declared)
    )
    fence_guard = (
        f'front_door="$profile/.local/bin/{cmd}"\n'
        f'if [ -x "$front_door" ] && ! grep -qF "{SHIM_MARKER}" "$front_door" 2>/dev/null; then\n'
        '    exec "$front_door" "$@"\n'
        "fi\n"
        '_mig_dir="$profile/.copilot-extensions/footprint-migration"\n'
        'if [ -f "$_mig_dir/recovery" ]; then\n'
        '    _sel="$(tr -d \' \\t\\r\\n\' < "$profile/.copilot-extensions/install-footprint" 2>/dev/null || true)"\n'
        '    if [ "$_sel" != "new" ] && [ "$_sel" != "legacy" ]; then\n'
        '        echo "Footprint migration recovery hold is active; refusing legacy shim entry." >&2\n'
        "        exit 126\n"
        "    fi\n"
        "fi\n"
        'if [ -f "$_mig_dir/fence" ]; then\n'
        '    _f_pid=""; _f_exp=""; _f_id=""\n'
        '    read -r _f_pid _f_exp _f_id _f_rest < "$_mig_dir/fence" 2>/dev/null || true\n'
        '    if [ -z "$_f_pid" ] || [ -z "$_f_exp" ] || [ -z "$_f_id" ]; then\n'
        '        echo "Footprint migration write fence is active; refusing legacy shim entry." >&2\n'
        "        exit 126\n"
        "    fi\n"
        '    if [ "${COPILOT_FOOTPRINT_FENCE_OWNER:-}" != "$_f_id" ]; then\n'
        '        _f_exp_i="${_f_exp%%.*}"\n'
        '        _f_now="$(date +%s 2>/dev/null || echo 0)"\n'
        '        case "$_f_pid:$_f_exp_i" in\n'
        '            *[!0-9:]*|*:*[!0-9]*) echo "Footprint migration write fence is active." >&2; exit 126 ;;\n'
        "        esac\n"
        '        if [ "$_f_exp_i" -gt "$_f_now" ] && kill -0 "$_f_pid" 2>/dev/null; then\n'
        '            echo "Footprint migration write fence is active; refusing legacy shim entry." >&2\n'
        "            exit 126\n"
        "        fi\n"
        "    fi\n"
        "fi\n"
        if app == "agent-worktrees"
        else ""
    )
    return (
        "#!/bin/sh\n"
        f"# {SHIM_MARKER}\n"
        "set -eu\n"
        'profile="${HOME:-${USERPROFILE:-}}"\n'
        f'new_root="$profile/.copilot-extensions/apps/{app}"\n'
        f'legacy_root="$profile/.{app}"\n'
        f"{remap_lines}\n"
        f'if [ -z "${{{declared}:-}}" ]; then\n'
        f'    export {declared}="$new_root"\n'
        "fi\n"
        'case "${WORKTREE_MANAGER_ENGINE_ARGV:-}" in\n'
        '    *".agent-worktrees"*) unset WORKTREE_MANAGER_ENGINE_ARGV ;;\n'
        "esac\n"
        f"{fence_guard}"
        'ver="$(tr -d \' \\t\\r\\n\' < "$new_root/current-version")"\n'
        f'exec "$new_root/versions/$ver/{cmd}.sh" "$@"\n'
    )


def _cmd_launcher_shim(app: str, cmd: str, root_env: str | None = None) -> str:
    declared = root_env or _default_root_env(app)
    env_vars = _root_env_names(app, declared)
    remap_calls = "".join(f"call :ce_remap {var}\r\n" for var in env_vars)
    fence_guard = (
        f'set "CE_FRONT_DOOR=%USERPROFILE%\\.local\\bin\\{cmd}.cmd"\r\n'
        'if exist "%CE_FRONT_DOOR%" (\r\n'
        f'    findstr /C:"{SHIM_MARKER}" "%CE_FRONT_DOOR%" >nul 2>nul\r\n'
        "    if errorlevel 1 goto ce_run_front_door\r\n"
        ")\r\n"
        'set "CE_MIG_DIR=%USERPROFILE%\\.copilot-extensions\\footprint-migration"\r\n'
        'if exist "%CE_MIG_DIR%\\recovery" (\r\n'
        "    call :ce_check_fence\r\n"
        "    if errorlevel 1 exit /b 126\r\n"
        ")\r\n"
        'if exist "%CE_MIG_DIR%\\fence" (\r\n'
        "    call :ce_check_fence\r\n"
        "    if errorlevel 1 exit /b 126\r\n"
        ")\r\n"
        if app == "agent-worktrees"
        else ""
    )
    fence_sub = (
        ":ce_run_front_door\r\n"
        'call "%CE_FRONT_DOOR%" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
        ":ce_check_fence\r\n"
        'powershell -NoProfile -NonInteractive -Command "'
        "$p=$env:USERPROFILE; $m=Join-Path $p '.copilot-extensions\\footprint-migration';"
        "if (Test-Path (Join-Path $m 'recovery')) {"
        "  $s=try{(Get-Content (Join-Path $p '.copilot-extensions\\install-footprint') -Raw -EA Stop).Trim()}catch{''};"
        "  if ($s -ne 'new' -and $s -ne 'legacy') { [Console]::Error.WriteLine('Footprint migration recovery hold is active.'); exit 126 }"
        "};"
        "$f=Join-Path $m 'fence';"
        "if (Test-Path $f) {"
        "  $r=try{(Get-Content $f -Raw -EA Stop).Trim()}catch{$null};"
        "  $a=if($r){$r -split '\\s+'}else{@()};"
        "  if ($a.Count -lt 3) { [Console]::Error.WriteLine('Footprint migration write fence is active.'); exit 126 };"
        "  if ($env:COPILOT_FOOTPRINT_FENCE_OWNER -ne $a[2]) {"
        "    $pid0=0;$exp0=0.0;"
        "    $ok=[int]::TryParse($a[0],[ref]$pid0) -and [double]::TryParse($a[1],[Globalization.NumberStyles]::Float,[Globalization.CultureInfo]::InvariantCulture,[ref]$exp0);"
        "    $now=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds();"
        "    if (-not $ok -or ($exp0 -gt $now -and (Get-Process -Id $pid0 -EA SilentlyContinue))) {"
        "      [Console]::Error.WriteLine('Footprint migration write fence is active.'); exit 126"
        "    }"
        "  }"
        '}"\r\n'
        "exit /b\r\n"
        if app == "agent-worktrees"
        else ""
    )
    return (
        "@echo off\r\n"
        f"REM {SHIM_MARKER}\r\n"
        "setlocal EnableExtensions DisableDelayedExpansion\r\n"
        f'set "CE_NEW_ROOT=%USERPROFILE%\\.copilot-extensions\\apps\\{app}"\r\n'
        f'set "CE_LEGACY_ROOT=%USERPROFILE%\\.{app}"\r\n'
        f"{remap_calls}"
        f'if not defined {declared} set "{declared}=%CE_NEW_ROOT%"\r\n'
        "if defined WORKTREE_MANAGER_ENGINE_ARGV (\r\n"
        '    echo "%WORKTREE_MANAGER_ENGINE_ARGV%" | findstr /I "\\.agent-worktrees" >nul'
        ' && set "WORKTREE_MANAGER_ENGINE_ARGV="\r\n'
        ")\r\n"
        f"{fence_guard}"
        'set /p CE_VER=<"%CE_NEW_ROOT%\\current-version"\r\n'
        f'call "%CE_NEW_ROOT%\\versions\\%CE_VER%\\{cmd}.cmd" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
        ":ce_remap\r\n"
        'set "CE_VAR=%~1"\r\n'
        'if not defined %CE_VAR% exit /b 0\r\n'
        "setlocal EnableDelayedExpansion\r\n"
        'set "CE_VAL=!%CE_VAR%:/=\\!"\r\n'
        'if "!CE_VAL:~-1!"=="\\" set "CE_VAL=!CE_VAL:~0,-1!"\r\n'
        'set "CE_OUT="\r\n'
        'if /I "!CE_VAL!"=="!CE_LEGACY_ROOT!" set "CE_OUT=!CE_NEW_ROOT!"\r\n'
        "if defined CE_OUT goto ce_remap_done\r\n"
        'set "CE_PREFIX=!CE_LEGACY_ROOT!\\"\r\n'
        'set "CE_TAIL=!CE_VAL:*%CE_PREFIX%=!"\r\n'
        'if /I "!CE_PREFIX!!CE_TAIL!"=="!CE_VAL!" set "CE_OUT=!CE_NEW_ROOT!\\!CE_TAIL!"\r\n'
        ":ce_remap_done\r\n"
        "if defined CE_OUT (\r\n"
        '    for /f "delims=" %%V in ("!CE_OUT!") do endlocal & set "%CE_VAR%=%%V"\r\n'
        ") else (\r\n"
        "    endlocal\r\n"
        ")\r\n"
        "exit /b 0\r\n"
        f"{fence_sub}"
    )


def _resolve_runtime_ps1_shim(default_app: str = "agent-worktrees") -> str:
    return (
        f"# {SHIM_MARKER}\n"
        "# Trace contract: normal/read-only/ready-v1\n"
        "param([ValidateSet('normal', 'read-only', 'ready')][string]$TraceMode = 'normal')\n"
        "$AgentRtPy = $null\n"
        "$AwPy = $null\n"
        "$profileRoot = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }\n"
        "$profileRoot = $profileRoot.TrimEnd('\\', '/')\n"
        f"$_rtRoot = if ($env:AGENT_RT_ROOT) {{ $env:AGENT_RT_ROOT }} else {{ Join-Path $profileRoot '.{default_app}' }}\n"
        "$_rtRoot = $_rtRoot.TrimEnd('\\', '/')\n"
        "$_rtParent = (Split-Path -Parent $_rtRoot).TrimEnd('\\', '/')\n"
        "$_rtLeaf = Split-Path -Leaf $_rtRoot\n"
        "$candidate = $_rtRoot\n"
        "if ($_rtLeaf.StartsWith('.') -and [string]::Equals($_rtParent.Replace('/', '\\'), $profileRoot.Replace('/', '\\'), [System.StringComparison]::OrdinalIgnoreCase)) {\n"
        "    $candidate = Join-Path (Join-Path (Join-Path $profileRoot '.copilot-extensions') 'apps') $_rtLeaf.TrimStart('.')\n"
        "}\n"
        "$verFile = Join-Path $candidate 'current-version'\n"
        "if (Test-Path -LiteralPath $verFile -PathType Leaf) {\n"
        "    $ver = (Get-Content -LiteralPath $verFile -Raw).Trim()\n"
        "    $slot = Join-Path (Join-Path $candidate 'versions') $ver\n"
        "    foreach ($rel in @('.venv\\Scripts\\python.exe', '.venv\\bin\\python')) {\n"
        "        $py = Join-Path $slot $rel\n"
        "        if (Test-Path -LiteralPath $py -PathType Leaf) {\n"
        "            $env:AGENT_RT_ROOT = $candidate\n"
        "            $AgentRtPy = $py\n"
        "            $AwPy = $py\n"
        "            break\n"
        "        }\n"
        "    }\n"
        "}\n"
    )


def _resolve_runtime_sh_shim(default_app: str = "agent-worktrees") -> str:
    return (
        "# shellcheck shell=sh\n"
        f"# {SHIM_MARKER}\n"
        "# Trace contract: normal/read-only/ready-v1\n"
        'AGENT_RT_PY=""\n'
        'AW_PY=""\n'
        '_rt_profile="${HOME:-${USERPROFILE:-}}"\n'
        '_rt_profile="${_rt_profile%/}"\n'
        f'_rt_root="${{AGENT_RT_ROOT:-$_rt_profile/.{default_app}}}"\n'
        '_rt_root="${_rt_root%/}"\n'
        '_rt_app="$_rt_root"\n'
        'case "$_rt_root" in\n'
        '    "$_rt_profile"/.*)\n'
        '        _rt_leaf="${_rt_root#"$_rt_profile"/}"\n'
        '        case "$_rt_leaf" in\n'
        '            */*) ;;\n'
        '            .*) _rt_app="$_rt_profile/.copilot-extensions/apps/${_rt_leaf#.}" ;;\n'
        '        esac\n'
        '        ;;\n'
        'esac\n'
        'if [ -f "$_rt_app/current-version" ]; then\n'
        '    _rt_ver="$(tr -d \' \\t\\r\\n\' < "$_rt_app/current-version")"\n'
        '    _rt_slot="$_rt_app/versions/$_rt_ver"\n'
        '    if [ -x "$_rt_slot/.venv/bin/python" ]; then\n'
        '        AGENT_RT_ROOT="$_rt_app"\n'
        '        export AGENT_RT_ROOT\n'
        '        AGENT_RT_PY="$_rt_slot/.venv/bin/python"\n'
        '        AW_PY="$AGENT_RT_PY"\n'
        '    elif [ -f "$_rt_slot/.venv/Scripts/python.exe" ]; then\n'
        '        AGENT_RT_ROOT="$_rt_app"\n'
        '        export AGENT_RT_ROOT\n'
        '        AGENT_RT_PY="$_rt_slot/.venv/Scripts/python.exe"\n'
        '        AW_PY="$AGENT_RT_PY"\n'
        "    fi\n"
        "fi\n"
    )


def _resolve_runtime_cmd_shim(default_app: str = "agent-worktrees") -> str:
    return (
        "@echo off\r\n"
        f"REM {SHIM_MARKER}\r\n"
        'set "AGENT_RT_PY="\r\n'
        'set "AW_PY="\r\n'
        'set "_CE_PROF=%USERPROFILE%"\r\n'
        'if "%_CE_PROF:~-1%"=="\\" set "_CE_PROF=%_CE_PROF:~0,-1%"\r\n'
        f'if defined AGENT_RT_ROOT (set "_CE_ROOT=%AGENT_RT_ROOT%") else (set "_CE_ROOT=%_CE_PROF%\\.{default_app}")\r\n'
        'set "_CE_ROOT=%_CE_ROOT:/=\\%"\r\n'
        'if "%_CE_ROOT:~-1%"=="\\" set "_CE_ROOT=%_CE_ROOT:~0,-1%"\r\n'
        'for %%I in ("%_CE_ROOT%") do (\r\n'
        '    set "_CE_DIR=%%~dpI"\r\n'
        '    set "_CE_LEAF=%%~nxI"\r\n'
        ")\r\n"
        'if "%_CE_DIR:~-1%"=="\\" set "_CE_DIR=%_CE_DIR:~0,-1%"\r\n'
        'set "_CE_APP=%_CE_ROOT%"\r\n'
        'if /I "%_CE_DIR%"=="%_CE_PROF%" if "%_CE_LEAF:~0,1%"=="." set "_CE_APP=%_CE_PROF%\\.copilot-extensions\\apps\\%_CE_LEAF:~1%"\r\n'
        'if not exist "%_CE_APP%\\current-version" exit /b 0\r\n'
        'set /p _CE_VER=<"%_CE_APP%\\current-version"\r\n'
        'set "_CE_PY=%_CE_APP%\\versions\\%_CE_VER%\\.venv\\Scripts\\python.exe"\r\n'
        'if exist "%_CE_PY%" (\r\n'
        '    set "AGENT_RT_ROOT=%_CE_APP%"\r\n'
        '    set "AGENT_RT_PY=%_CE_PY%"\r\n'
        '    set "AW_PY=%_CE_PY%"\r\n'
        ")\r\n"
    )


_RETAINED_SERVICE_ENTRYPOINTS: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    "agent-codespaces": (
        ("codespaces-owner", "AGENT_CODESPACES_HOME", ("agent_codespaces", "owner")),
    ),
    "agent-logger": (
        ("logger-sync", "AGENT_LOGGER_HOME", ("agent_logger.sync.engine",)),
    ),
}


def _service_entrypoint_ps1_shim(app: str, root_env: str, module_args: tuple[str, ...]) -> str:
    mod_tokens = ", ".join(f"'{tok}'" for tok in module_args)
    return (
        f"# {SHIM_MARKER}\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$profileRoot = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }\n"
        f"$newRoot = Join-Path (Join-Path (Join-Path $profileRoot '.copilot-extensions') 'apps') '{app}'\n"
        f"[Environment]::SetEnvironmentVariable('{root_env}', $newRoot)\n"
        "$env:AGENT_RT_ROOT = $newRoot\n"
        "$verFile = Join-Path $newRoot 'current-version'\n"
        "if (-not (Test-Path -LiteralPath $verFile -PathType Leaf)) {\n"
        f"    throw \"Selected application '{app}' has no current-version at $verFile\"\n"
        "}\n"
        "$ver = (Get-Content -LiteralPath $verFile -Raw).Trim()\n"
        "$slot = Join-Path (Join-Path $newRoot 'versions') $ver\n"
        "$py = $null\n"
        "foreach ($rel in @('.venv\\Scripts\\python.exe', '.venv\\bin\\python')) {\n"
        "    $cand = Join-Path $slot $rel\n"
        "    if (Test-Path -LiteralPath $cand -PathType Leaf) { $py = $cand; break }\n"
        "}\n"
        "if (-not $py) { throw \"Selected application interpreter not found under $slot\" }\n"
        "Remove-Item Env:PYTHONHOME, Env:PYTHONPATH -ErrorAction SilentlyContinue\n"
        "$env:PYTHONUTF8 = '1'\n"
        f"& $py -I -B -X utf8 -m @({mod_tokens}) @args\n"
        "exit $LASTEXITCODE\n"
    )


def _service_entrypoint_sh_shim(app: str, root_env: str, module_args: tuple[str, ...]) -> str:
    mod_tokens = " ".join(f"'{tok}'" for tok in module_args)
    return (
        "#!/bin/sh\n"
        f"# {SHIM_MARKER}\n"
        "set -eu\n"
        'profile="${HOME:-${USERPROFILE:-}}"\n'
        f'new_root="$profile/.copilot-extensions/apps/{app}"\n'
        f'export {root_env}="$new_root"\n'
        'export AGENT_RT_ROOT="$new_root"\n'
        'ver="$(tr -d \' \\t\\r\\n\' < "$new_root/current-version")"\n'
        'slot="$new_root/versions/$ver"\n'
        'if [ -x "$slot/.venv/bin/python" ]; then\n'
        '    py="$slot/.venv/bin/python"\n'
        'elif [ -f "$slot/.venv/Scripts/python.exe" ]; then\n'
        '    py="$slot/.venv/Scripts/python.exe"\n'
        "else\n"
        '    echo "Selected application interpreter not found under $slot" >&2\n'
        "    exit 126\n"
        "fi\n"
        "unset PYTHONHOME PYTHONPATH\n"
        "export PYTHONUTF8=1\n"
        f'exec "$py" -I -B -X utf8 -m {mod_tokens} "$@"\n'
    )


_SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


def _is_safe_version(value: str) -> bool:
    return bool(
        value
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and ":" not in value
        and "\x00" not in value
        and _SAFE_VERSION_RE.fullmatch(value)
    )


def _installed_apps(home: Path) -> list[tuple[str, str]]:
    apps_root = states.suite_root(home) / "apps"
    if not apps_root.is_dir():
        return []
    found: list[tuple[str, str]] = []
    for entry in sorted(apps_root.iterdir()):
        if not entry.is_dir() or not _APP_NAME_RE.fullmatch(entry.name):
            continue
        current = entry / "current-version"
        if not current.is_file():
            continue
        version = current.read_text(encoding="utf-8", errors="replace").strip()
        if _is_safe_version(version):
            found.append((entry.name, version))
    return found


def _discovered_versions(home: Path, app: str, new_version: str) -> list[str]:
    versions: set[str] = {new_version} if _is_safe_version(new_version) else set()
    legacy_root = home / f".{app}"
    legacy_current = legacy_root / "current-version"
    if legacy_current.is_file():
        val = legacy_current.read_text(encoding="utf-8", errors="replace").strip()
        if _is_safe_version(val):
            versions.add(val)
    versions_dir = legacy_root / "versions"
    if versions_dir.is_dir():
        for child in versions_dir.iterdir():
            if child.is_dir() and _is_safe_version(child.name):
                versions.add(child.name)
    local_bin = home / ".local" / "bin"
    for suffix in ("", ".ps1", ".cmd", ".sh"):
        door = local_bin / f"{app}{suffix}"
        if door.is_file() and not door.is_symlink():
            text = door.read_text(encoding="utf-8", errors="replace")
            for match in _VERSION_REF_RE.finditer(text):
                if _is_safe_version(match.group(1)):
                    versions.add(match.group(1))
    return sorted(versions)


_FENCE_MARKERS = ("AW_FENCED", "AwFenced", "%~dp0agent-worktrees.ps1", follow.MARKER)


def _is_stale_legacy_door(path: Path, app: str) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    if SHIM_MARKER in text:
        return True
    if app == "agent-worktrees" and any(marker in text for marker in _FENCE_MARKERS):
        return False
    if f".copilot-extensions/apps/{app}" in text or f".copilot-extensions\\apps\\{app}" in text:
        return False
    return f".{app}" in text


def _collect_targets(home: Path) -> list[tuple[Path, bytes, bool]]:
    """Return ``(path, content_bytes, executable)`` for all shims to install."""
    targets: list[tuple[Path, bytes, bool]] = []
    apps = _installed_apps(home)
    app_names = {name for name, _ in apps}
    if "agent-worktrees" in app_names:
        aw_bin = home / ".agent-worktrees" / "bin"
        canonical_dir = forwarding.source(home)
        for name, fallback_content, executable in (
            ("resolve-runtime.ps1", _resolve_runtime_ps1_shim().encode("utf-8"), False),
            ("resolve-runtime.sh", _resolve_runtime_sh_shim().encode("utf-8"), True),
            ("resolve-runtime.cmd", _resolve_runtime_cmd_shim().encode("utf-8"), False),
        ):
            dest = aw_bin / name
            if dest.is_file() and not dest.is_symlink():
                existing = dest.read_bytes()
                if follow.MARKER.encode("utf-8") in existing and not is_shim_bytes(existing):
                    continue
            content = (
                (canonical_dir / name).read_bytes()
                if canonical_dir is not None and (canonical_dir / name).is_file()
                else fallback_content
            )
            targets.append((dest, content, executable))
    local_bin = home / ".local" / "bin"
    for app, new_version in apps:
        if app in states.SSH_CARRIERS:
            continue
        root_env = _declared_root_environment(home, app, new_version)
        ps1 = _ps1_launcher_shim(app, app, root_env).encode("utf-8")
        sh = _sh_launcher_shim(app, app, root_env).encode("utf-8")
        cmd = _cmd_launcher_shim(app, app, root_env).encode("utf-8")
        legacy_root = home / f".{app}"
        for version in _discovered_versions(home, app, new_version):
            slot = legacy_root / "versions" / version
            targets.extend([
                (slot / f"{app}.ps1", ps1, False),
                (slot / f"{app}.cmd", cmd, False),
                (slot / f"{app}.sh", sh, True),
            ])
            if (slot / "bin").is_dir() or os.name != "nt":
                targets.append((slot / "bin" / app, sh, True))
        if (legacy_root / "bin").is_dir():
            targets.extend([
                (legacy_root / "bin" / f"{app}.ps1", ps1, False),
                (legacy_root / "bin" / f"{app}.cmd", cmd, False),
                (legacy_root / "bin" / f"{app}.sh", sh, True),
                (legacy_root / "bin" / app, sh, True),
            ])
            if app != "agent-worktrees":
                for name, content, executable in (
                    ("resolve-runtime.ps1", _resolve_runtime_ps1_shim(app).encode("utf-8"), False),
                    ("resolve-runtime.sh", _resolve_runtime_sh_shim(app).encode("utf-8"), True),
                    ("resolve-runtime.cmd", _resolve_runtime_cmd_shim(app).encode("utf-8"), False),
                ):
                    dest = legacy_root / "bin" / name
                    if dest.is_file() and not dest.is_symlink():
                        targets.append((dest, content, executable))
                for stem, svc_env, mod_args in _RETAINED_SERVICE_ENTRYPOINTS.get(app, ()):
                    for suffix, content, executable in (
                        (".ps1", _service_entrypoint_ps1_shim(app, svc_env, mod_args).encode("utf-8"), False),
                        (".sh", _service_entrypoint_sh_shim(app, svc_env, mod_args).encode("utf-8"), True),
                    ):
                        dest = legacy_root / "bin" / f"{stem}{suffix}"
                        if dest.is_file() and not dest.is_symlink():
                            targets.append((dest, content, executable))
        runtime_root_pointer = states.suite_root(home) / app / "runtime-root"
        if runtime_root_pointer.is_file() and not runtime_root_pointer.is_symlink():
            new_app_root = states.suite_root(home) / "apps" / app
            targets.append((runtime_root_pointer, f"{new_app_root}\n".encode("utf-8"), False))
        for suffix, content, executable in (
            (".ps1", ps1, False),
            (".cmd", cmd, False),
            (".sh", sh, True),
            ("", sh, True),
        ):
            door = local_bin / f"{app}{suffix}"
            if _is_stale_legacy_door(door, app):
                targets.append((door, content, executable))
    return targets


def _load_ledger(home: Path) -> dict[str, dict[str, Any]]:
    path = ledger_path(home)
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("entries", []) if isinstance(data, dict) else []
    return {entry["path"]: entry for entry in entries if isinstance(entry, dict) and "path" in entry}


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes(data)
        copying.replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _save_ledger(home: Path, entries: dict[str, dict[str, Any]]) -> None:
    path = ledger_path(home)
    payload = copying.json_bytes({
        "schema": "copilot-extensions.footprint-legacy-shims",
        "version": 1,
        "entries": [entries[key] for key in sorted(entries)],
    })
    _atomic_write(path, payload)


def _target_is_current(
    target: Path,
    content: bytes,
    content_sha: str,
    executable: bool,
    entry: dict[str, Any] | None,
    *,
    platform_name: str | None = None,
) -> bool:
    if entry is None or entry.get("installedSha256") != content_sha:
        return False
    if not target.is_file() or target.is_symlink():
        return False
    try:
        if target.read_bytes() != content:
            return False
        if executable and (os.name if platform_name is None else platform_name) != "nt":
            mode = stat.S_IMODE(target.stat().st_mode)
            if not (mode & stat.S_IXUSR) or mode != 0o755:
                return False
    except OSError:
        return False
    return True


def _ensure_parent_dirs(path: Path) -> list[str]:
    created: list[str] = []
    missing: list[Path] = []
    cur = path.parent
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        created.append(str(directory))
    return created


def install(home: Path, *, enabled: bool | None = None) -> dict[str, Any]:
    """Install legacy-footprint forwarding shims when selector == ``new``."""
    if not shims_enabled(enabled):
        return {"status": "skipped", "reason": "disabled", "installed": 0}
    if footprints.install_footprint(home) != "new":
        return {"status": "skipped", "reason": "selector-not-new", "installed": 0}
    entries = _load_ledger(home)
    backups = backup_dir(home)
    backups.mkdir(parents=True, exist_ok=True)
    pending: list[tuple[Path, bytes, bool]] = []
    ledger_dirty = False
    for target, content, executable in _collect_targets(home):
        key = str(target)
        if target.is_symlink() or target.is_dir():
            continue
        content_sha = hashlib.sha256(content).hexdigest()
        if _target_is_current(target, content, content_sha, executable, entries.get(key)):
            continue
        if key not in entries:
            if target.is_file():
                original = target.read_bytes()
                if is_shim_bytes(original):
                    entries[key] = {"path": key, "existed": False, "createdDirs": []}
                else:
                    digest = hashlib.sha256(original).hexdigest()
                    backup_file = backups / f"{digest}.bin"
                    if not backup_file.exists():
                        _atomic_write(backup_file, original)
                    entries[key] = {
                        "path": key,
                        "existed": True,
                        "backup": str(backup_file),
                        "sha256": digest,
                        "mode": target.stat().st_mode,
                        "createdDirs": [],
                    }
            else:
                created_dirs = _ensure_parent_dirs(target)
                entries[key] = {"path": key, "existed": False, "createdDirs": created_dirs}
            ledger_dirty = True
        else:
            _ensure_parent_dirs(target)
        if entries[key].get("installedSha256") != content_sha:
            entries[key]["installedSha256"] = content_sha
            ledger_dirty = True
        pending.append((target, content, executable))
    # Persist backup mappings once before replacing any target so a mid-run
    # write/chmod failure still has a durable restoration record on rollback/retry,
    # without rewriting the full ledger on every loop iteration.
    if ledger_dirty or not ledger_path(home).is_file():
        _save_ledger(home, entries)
    written = 0
    for target, content, executable in pending:
        _atomic_write(target, content)
        if executable and os.name != "nt":
            target.chmod(0o755)
        written += 1
    return {"status": "installed", "installed": written, "tracked": len(entries)}


def _matches_installed(data: bytes, entry: dict[str, Any]) -> bool:
    if is_shim_bytes(data):
        return True
    installed_sha = entry.get("installedSha256")
    return isinstance(installed_sha, str) and hashlib.sha256(data).hexdigest() == installed_sha


def _forwarded_shim_entry(
    forwarding_record: dict[str, Any] | None, target: Path, current_bytes: bytes, entry: dict[str, Any],
) -> dict[str, Any] | None:
    """Return the rollback forwarding entry if ``_forward()`` replaced our installed shim at ``target``."""
    if forwarding_record is None:
        return None
    installed_sha = entry.get("installedSha256")
    if not isinstance(installed_sha, str) or not installed_sha:
        return None
    current_sha = hashlib.sha256(current_bytes).hexdigest()
    for fwd in forwarding_record.get("entries", ()):
        if (
            isinstance(fwd, dict)
            and fwd.get("status") == "forwarded"
            and fwd.get("path") == str(target)
            and fwd.get("original") == installed_sha
            and fwd.get("forwarded") == current_sha
        ):
            return fwd
    return None


def _defer_canonical_resolver(
    forwarding_folder: Path | None,
    forwarding_record: dict[str, Any] | None,
    home: Path,
    target: Path,
    current_bytes: bytes,
    entry: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Defer restoring/removing a follow-aware legacy resolver until ``report_unforward()``."""
    from . import footprint_migration_forwarding as forwarding

    if forwarding_folder is None:
        return forwarding_record, None
    if target.parent != forwarding.legacy_bin(home) or target.name not in forwarding.NAMES:
        return forwarding_record, None
    if not forwarding._follow_aware(current_bytes):
        return forwarding_record, None
    fwd = _forwarded_shim_entry(forwarding_record, target, current_bytes, entry)
    if fwd is not None:
        return forwarding_record, fwd
    if not _matches_installed(current_bytes, entry):
        return forwarding_record, None
    if forwarding_record is None:
        forwarding_record = {
            "schema": forwarding.SCHEMA,
            "version": 1,
            "bin": str(forwarding.legacy_bin(home)),
            "entries": [],
        }
    entries_list = forwarding_record.setdefault("entries", [])
    entries_list[:] = [
        item for item in entries_list
        if not (isinstance(item, dict) and item.get("name") == target.name)
    ]
    new_fwd: dict[str, Any] = {
        "name": target.name,
        "status": "forwarded",
        "path": str(target),
        "forwarded": hashlib.sha256(current_bytes).hexdigest(),
    }
    if entry.get("existed"):
        new_fwd["backup"] = str(forwarding_folder / "forwarding" / target.name)
    entries_list.append(new_fwd)
    return forwarding_record, new_fwd


def remove(home: Path, *, forwarding_folder: Path | None = None) -> dict[str, Any]:
    """Remove installed shims and restore pre-shim legacy files byte-for-byte."""
    from . import footprint_migration_copy as copying
    from . import footprint_migration_forwarding as forwarding

    entries = _load_ledger(home)
    if not entries:
        return {"status": "noop", "restored": 0, "removed": 0}
    forwarding_record = forwarding.read_record(forwarding_folder) if forwarding_folder is not None else None
    ordered = list(reversed(list(entries.values())))
    validated_backups: dict[str, bytes] = {}
    forwarded_matches: dict[str, dict[str, Any]] = {}
    for entry in ordered:
        target = Path(entry["path"])
        if target.is_file() and not target.is_symlink():
            current_bytes = target.read_bytes()
            forwarding_record, fwd = _defer_canonical_resolver(
                forwarding_folder, forwarding_record, home, target, current_bytes, entry,
            )
            if fwd is not None:
                forwarded_matches[entry["path"]] = fwd
            elif not _matches_installed(current_bytes, entry):
                continue
        if not entry.get("existed"):
            continue
        backup_raw = entry.get("backup")
        if not isinstance(backup_raw, str) or not backup_raw:
            raise RuntimeError(f"legacy shim backup path missing for {target}")
        backup = Path(backup_raw)
        if not backup.is_file():
            raise RuntimeError(f"legacy shim backup file missing for {target}: {backup}")
        data = backup.read_bytes()
        expected_sha = entry.get("sha256")
        if isinstance(expected_sha, str) and hashlib.sha256(data).hexdigest() != expected_sha:
            raise RuntimeError(f"legacy shim backup corrupted for {target}: {backup}")
        validated_backups[entry["path"]] = data
    restored = removed = skipped = 0
    forwarding_updated = False
    for entry in ordered:
        target = Path(entry["path"])
        fwd = forwarded_matches.get(entry["path"])
        if fwd is not None:
            # Leave the canonical follow-aware resolver in place until the write fence
            # lifts, but rewrite its forwarding backup so unforwarding restores the
            # pre-shim legacy file (or removes it) instead of resurrecting our shim.
            if entry.get("existed"):
                original_data = validated_backups[entry["path"]]
                copying.write_private(Path(str(fwd["backup"])), original_data)
                fwd["original"] = hashlib.sha256(original_data).hexdigest()
                if os.name != "nt" and isinstance(entry.get("mode"), int):
                    fwd["mode"] = entry["mode"] & 0o777
                restored += 1
            else:
                fwd["removeOnRestore"] = True
                removed += 1
            forwarding_updated = True
            continue
        if target.is_file() and not target.is_symlink() and not _matches_installed(target.read_bytes(), entry):
            skipped += 1
            continue
        if entry.get("existed"):
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(target, validated_backups[entry["path"]])
            if os.name != "nt" and isinstance(entry.get("mode"), int):
                target.chmod(entry["mode"] & 0o777)
            restored += 1
        else:
            if target.exists() and not target.is_dir():
                target.unlink()
                removed += 1
            for directory_str in reversed(entry.get("createdDirs", ())):
                directory = Path(directory_str)
                try:
                    directory.rmdir()
                except OSError:
                    pass
    if forwarding_updated and forwarding_folder is not None and forwarding_record is not None:
        copying.write_json_private(forwarding._record_path(forwarding_folder), forwarding_record)
    lpath = ledger_path(home)
    if lpath.is_file():
        lpath.unlink()
    bdir = backup_dir(home)
    if bdir.is_dir():
        for child in bdir.iterdir():
            try:
                child.unlink()
            except OSError:
                pass
        try:
            bdir.rmdir()
        except OSError:
            pass
    return {"status": "removed", "restored": restored, "removed": removed, "skipped": skipped}


def reinstate_on_failure(
    home: Path, *, selector: str, journal: dict[str, Any], field: str,
    prefix: str, restart: list[str],
) -> tuple[str, str] | None:
    """Re-install legacy shims if rollback aborted while ``new`` stays selected."""
    if selector != "new":
        return None
    try:
        # Force reinstatement independently of COPILOT_FOOTPRINT_LEGACY_SHIMS=0:
        # rollback already removed live shims while 'new' remains selected.
        install(home, enabled=True)
    except Exception as reinstate:  # noqa: BLE001 - hold maintenance on partial restore
        journal.update(
            state="legacy-shims-uncertain",
            restart=restart,
            **{field: f"{prefix}{type(reinstate).__name__}: {reinstate}"},
        )
        return ("legacy-shims-uncertain", "new")
    return None


def uncertain_recovery_message(
    *, side: str, selector_file: Path, marker: Path, sidecar: Path,
    recovery_file: Path, starts: list[str],
) -> str:
    """Operator guidance when legacy-shim installation/restoration failed mid-rollback."""
    repair = (
        "repair the new-footprint forwarding shims (for example via 'worktree-manager update')"
        if side == "new"
        else "restore the legacy launchers from the migration snapshot (or re-run legacy installers)"
    )
    return (
        f"legacy forwarding shims were left incomplete while '{side}' remains selected "
        f"in {selector_file}; services stay stopped and maintenance stays held. "
        f"To recover: keep '{side}' in {selector_file}, {repair}, "
        f"then remove {marker}, {sidecar} and {recovery_file}, run 'worktree-manager mux-daemon "
        "ensure', then start "
        + (", ".join(starts) if starts else "nothing: no service was stopped")
    )
