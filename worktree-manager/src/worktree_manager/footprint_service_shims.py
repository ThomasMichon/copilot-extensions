"""Retained legacy-footprint service-entrypoint shims for Windows and POSIX.

When a migrated machine runs under ``install-footprint=new``, retained scheduled
tasks or systemd units may still launch legacy ``~/.<app>/bin/<entrypoint>``
scripts. These shims preserve each launcher's exact platform CLI contract while
redirecting both the Python interpreter and the application's state-root
environment variable to ``~/.copilot-extensions/apps/<app>``.
"""

from __future__ import annotations

import re
from pathlib import Path

_LOGGER_REPO_ENV_LINE_RE = re.compile(
    r"^\$env:(AGENT_LOGGER_REPO_CONFIG|AGENT_WORKTREES_REPOS_YAML)\s*=\s*'(?:[^']|'')*'$"
)


def extract_logger_repo_config_lines(text: str) -> tuple[str, ...]:
    """Extract literal repository-config assignments from ``session-sync-task.ps1``."""
    found: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = _LOGGER_REPO_ENV_LINE_RE.fullmatch(line)
        if match and match.group(1) not in found:
            found[match.group(1)] = line
    return tuple(
        found[key]
        for key in ("AGENT_LOGGER_REPO_CONFIG", "AGENT_WORKTREES_REPOS_YAML")
        if key in found
    )


def _ps1_select_python_block(app: str, root_env: str) -> str:
    return (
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
    )


def codespaces_owner_ps1_shim(marker: str) -> str:
    """PowerShell shim matching ``plugins/agent-codespaces/scripts/codespaces-owner.ps1``."""
    return (
        "param([switch]$EnsureSelected)\n"
        f"# {marker}\n"
        "$ErrorActionPreference = 'Stop'\n"
        "if ($EnsureSelected -and $args.Count) {\n"
        "    throw 'Selected-owner ensure does not accept command arguments.'\n"
        "}\n"
        "$_arguments = @($args)\n"
        + _ps1_select_python_block("agent-codespaces", "AGENT_CODESPACES_HOME")
        + "Remove-Item Env:PYTHONHOME, Env:PYTHONPATH -ErrorAction SilentlyContinue\n"
        "$env:PYTHONUTF8 = '1'\n"
        "$_previousLocation = Get-Location\n"
        "try {\n"
        "    Set-Location -LiteralPath $newRoot\n"
        "    $ErrorActionPreference = 'Continue'\n"
        "    if ($EnsureSelected) {\n"
        "        & $py -I -B -X utf8 -c "
        "'from agent_codespaces.connection_owner import ensure_owner_running; "
        "raise SystemExit(0 if ensure_owner_running(None) else 1)'\n"
        "    } elseif ($PSVersionTable.PSVersion -lt [version]'7.3' -or\n"
        "        (Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue) -eq 'Legacy') {\n"
        "        $_json = ConvertTo-Json -InputObject $_arguments -Compress\n"
        "        $_encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($_json))\n"
        "        $_bootstrap = \"import base64,json,runpy,sys;sys.argv=['agent_codespaces']+"
        "json.loads(base64.b64decode(sys.argv[1]));"
        "runpy.run_module('agent_codespaces',run_name='__main__',alter_sys=True)\"\n"
        "        & $py -I -B -X utf8 -c $_bootstrap $_encoded\n"
        "    } else {\n"
        "        & $py -I -B -X utf8 -m agent_codespaces @_arguments\n"
        "    }\n"
        "    $_exitCode = $LASTEXITCODE\n"
        "} finally {\n"
        "    Set-Location -LiteralPath $_previousLocation.ProviderPath\n"
        "}\n"
        "exit $_exitCode\n"
    )


def logger_sync_task_ps1_shim(
    marker: str, *, repo_config_lines: tuple[str, ...] = (),
) -> str:
    """PowerShell shim matching ``bin/session-sync-task.ps1`` (from ``logger-sync.ps1``)."""
    repo_block = "".join(f"{line}\n" for line in repo_config_lines)
    return (
        f"# {marker}\n"
        "$ErrorActionPreference = 'Stop'\n"
        "if ($args.Count) {\n"
        "    throw 'Scheduled Logger sync does not accept command arguments.'\n"
        "}\n"
        + _ps1_select_python_block("agent-logger", "AGENT_LOGGER_HOME")
        + repo_block
        + "Remove-Item Env:PYTHONHOME, Env:PYTHONPATH -ErrorAction SilentlyContinue\n"
        "$env:PYTHONUTF8 = '1'\n"
        "$_previousLocation = Get-Location\n"
        "try {\n"
        "    Set-Location -LiteralPath $newRoot\n"
        "    $ErrorActionPreference = 'Continue'\n"
        "    $_exitCode = 1\n"
        "    $LASTEXITCODE = 1\n"
        "    & $py -I -B -X utf8 -m agent_logger.sync.engine run --prune\n"
        "    $_commandSucceeded = $?\n"
        "    if ($_commandSucceeded -or ($LASTEXITCODE -is [int] -and $LASTEXITCODE -ne 0)) {\n"
        "        $_exitCode = $LASTEXITCODE\n"
        "    }\n"
        "} finally {\n"
        "    Set-Location -LiteralPath $_previousLocation.ProviderPath\n"
        "}\n"
        "exit $_exitCode\n"
    )


def _sh_service_entrypoint_shim(
    marker: str,
    app: str,
    root_env: str,
    module_args: tuple[str, ...],
    *,
    chdir_root: bool = False,
) -> str:
    mod_tokens = " ".join(f"'{tok}'" for tok in module_args)
    cd_line = 'cd -- "$new_root"\n' if chdir_root else ""
    return (
        "#!/bin/sh\n"
        f"# {marker}\n"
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
        f"{cd_line}"
        f'exec "$py" -I -B -X utf8 -m {mod_tokens} "$@"\n'
    )


def _dispatch_runtime_gate_ps1_shim(marker: str) -> str:
    """PowerShell shim for retained ``~/.agent-dispatch/bin/runtime-gate.ps1``."""
    return (
        f"# {marker}\n"
        "# launcher-capability: pipeline-input/v1\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$OutputEncoding = [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)\n"
        "$_pipelineInput = $MyInvocation.ExpectingInput\n"
        "$_arguments = @($args)\n"
        "$_module = 'agent_dispatch'\n"
        "if ($env:AGENT_DISPATCH_COMMAND_MODULE) {\n"
        "    if ($env:AGENT_DISPATCH_COMMAND_MODULE -cnotin @('agent_dispatch', 'agent_dispatch.board_cli')) {\n"
        "        [Console]::Error.WriteLine('[agent-dispatch] unsupported command module.')\n"
        "        exit 126\n"
        "    }\n"
        "    $_module = $env:AGENT_DISPATCH_COMMAND_MODULE\n"
        "}\n"
        + _ps1_select_python_block("agent-dispatch", "AGENT_DISPATCH_INSTALL_DIR")
        + "Remove-Item Env:AGENT_DISPATCH_PAYLOAD_ROOT, Env:PYTHONHOME, Env:PYTHONPATH -ErrorAction SilentlyContinue\n"
        "$env:PYTHONUTF8 = '1'\n"
        "$ErrorActionPreference = 'Continue'\n"
        "$_useBootstrap = ($PSVersionTable.PSVersion -lt [version]'7.3') -or\n"
        "    ((Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue) -eq 'Legacy')\n"
        "if ($_useBootstrap) {\n"
        "    $_json = ConvertTo-Json -InputObject $_arguments -Compress\n"
        "    $_encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($_json))\n"
        "    $_bootstrap = \"import base64,json,runpy,sys;m=sys.argv[1];sys.argv=[m]+\"\n"
        "    $_bootstrap += \"json.loads(base64.b64decode(sys.argv[2]));runpy.run_module(m,run_name='__main__',alter_sys=True)\"\n"
        "    if ($_pipelineInput) {\n"
        "        (Get-Variable input -ValueOnly) | & $py -I -B -X utf8 -c $_bootstrap $_module $_encoded\n"
        "    } else {\n"
        "        & $py -I -B -X utf8 -c $_bootstrap $_module $_encoded\n"
        "    }\n"
        "} elseif ($_pipelineInput) {\n"
        "    (Get-Variable input -ValueOnly) | & $py -I -B -X utf8 -m $_module @_arguments\n"
        "} else {\n"
        "    & $py -I -B -X utf8 -m $_module @_arguments\n"
        "}\n"
        "exit $LASTEXITCODE\n"
    )


def _dispatch_runtime_gate_sh_shim(marker: str) -> str:
    """POSIX shim for retained ``~/.agent-dispatch/bin/runtime-gate.sh``."""
    return (
        "#!/bin/sh\n"
        f"# {marker}\n"
        "set -eu\n"
        'case "${AGENT_DISPATCH_COMMAND_MODULE:-agent_dispatch}" in\n'
        '    agent_dispatch|agent_dispatch.board_cli) _module="${AGENT_DISPATCH_COMMAND_MODULE:-agent_dispatch}" ;;\n'
        "    *) printf '[agent-dispatch] unsupported command module.\\n' >&2; exit 126 ;;\n"
        "esac\n"
        'profile="${HOME:-${USERPROFILE:-}}"\n'
        'new_root="$profile/.copilot-extensions/apps/agent-dispatch"\n'
        'export AGENT_DISPATCH_INSTALL_DIR="$new_root"\n'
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
        "unset AGENT_DISPATCH_PAYLOAD_ROOT PYTHONHOME PYTHONPATH\n"
        "export PYTHONUTF8=1\n"
        'exec "$py" -I -B -X utf8 -m "$_module" "$@"\n'
    )


def _index_service_runtime_ps1_shim(marker: str) -> str:
    """PowerShell dot-sourced shim for retained ``~/.agent-index/bin/service-runtime.ps1``."""
    return (
        "param(\n"
        "    [Parameter(Mandatory)][string]$Root,\n"
        "    [Parameter(Mandatory)][string]$Uv,\n"
        "    [string]$LegacyPython = ''\n"
        ")\n"
        f"# {marker}\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$IndexServicePython = $null\n"
        "$IndexServiceRoot = $Root\n"
        "$profileRoot = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }\n"
        "$legacyIndex = Join-Path $profileRoot '.agent-index'\n"
        "$isService = (-not $LegacyPython) -and [string]::Equals(\n"
        "    $Root.TrimEnd('\\', '/').Replace('/', '\\'),\n"
        "    $legacyIndex.TrimEnd('\\', '/').Replace('/', '\\'),\n"
        "    [System.StringComparison]::OrdinalIgnoreCase\n"
        ")\n"
        "$targetRoot = if ($isService) {\n"
        "    Join-Path (Join-Path (Join-Path $profileRoot '.copilot-extensions') 'apps') 'agent-index'\n"
        "} else {\n"
        "    $Root\n"
        "}\n"
        "$py = $null\n"
        "$verFile = Join-Path $targetRoot 'current-version'\n"
        "if (Test-Path -LiteralPath $verFile -PathType Leaf) {\n"
        "    $ver = (Get-Content -LiteralPath $verFile -Raw).Trim()\n"
        "    $slot = Join-Path (Join-Path $targetRoot 'versions') $ver\n"
        "    foreach ($rel in @('.venv\\Scripts\\python.exe', '.venv\\bin\\python', 'Scripts\\python.exe', 'bin\\python')) {\n"
        "        $cand = Join-Path $slot $rel\n"
        "        if (Test-Path -LiteralPath $cand -PathType Leaf) { $py = $cand; break }\n"
        "    }\n"
        "}\n"
        "if (-not $py -and $LegacyPython -and (Test-Path -LiteralPath $LegacyPython -PathType Leaf)) {\n"
        "    $py = $LegacyPython\n"
        "}\n"
        "if (-not $py) { throw \"Selected application interpreter not found under $targetRoot\" }\n"
        "Remove-Item Env:PYTHONPATH, Env:PYTHONHOME -ErrorAction SilentlyContinue\n"
        "$env:AGENT_INDEX_UV = $Uv\n"
        "$IndexServiceRoot = $targetRoot\n"
        "$IndexServicePython = $py\n"
        "if ($isService) {\n"
        "    $env:AGENT_INDEX_HOME = $targetRoot\n"
        "    $env:AGENT_RT_ROOT = $targetRoot\n"
        "    $svcEnv = Join-Path $targetRoot 'service.env'\n"
        "    if (Test-Path -LiteralPath $svcEnv -PathType Leaf) {\n"
        "        Get-Content -LiteralPath $svcEnv | ForEach-Object {\n"
        "            $line = $_.Trim()\n"
        "            if ($line -and -not $line.StartsWith('#') -and $line.Contains('=')) {\n"
        "                $k, $v = $line.Split('=', 2)\n"
        "                [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), 'Process')\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )


def _index_service_runtime_sh_shim(marker: str) -> str:
    """POSIX shim for retained ``~/.agent-index/bin/service-runtime.sh``."""
    return (
        "#!/bin/bash\n"
        f"# {marker}\n"
        "set -euo pipefail\n"
        'root="${1:?runtime root required}"\n'
        'uv="${2:?prepared uv required}"\n'
        'mode="${3:?service or engine required}"\n'
        'legacy_python="${4:-}"\n'
        "shift 4\n"
        '[[ "$root" == /* && ( "$mode" == service || "$mode" == engine ) ]] || exit 126\n'
        'profile="${HOME:-${USERPROFILE:-}}"\n'
        'if [[ "$mode" == service ]]; then\n'
        '    app_root="$profile/.copilot-extensions/apps/agent-index"\n'
        '    export AGENT_INDEX_HOME="$app_root"\n'
        '    export AGENT_RT_ROOT="$app_root"\n'
        '    env_file="$app_root/service.env"\n'
        "else\n"
        '    app_root="$root"\n'
        '    export AGENT_INDEX_ENGINE_HOME="$app_root"\n'
        '    env_file="$app_root/engine.env"\n'
        "fi\n"
        'py=""\n'
        'if [[ -f "$app_root/current-version" ]]; then\n'
        '    ver="$(tr -d \' \\t\\r\\n\' < "$app_root/current-version")"\n'
        '    slot="$app_root/versions/$ver"\n'
        '    if [[ -x "$slot/.venv/bin/python" ]]; then\n'
        '        py="$slot/.venv/bin/python"\n'
        '    elif [[ -x "$slot/bin/python" ]]; then\n'
        '        py="$slot/bin/python"\n'
        '    elif [[ -f "$slot/.venv/Scripts/python.exe" ]]; then\n'
        '        py="$slot/.venv/Scripts/python.exe"\n'
        "    fi\n"
        "fi\n"
        'if [[ -z "$py" && "$mode" == engine && -n "$legacy_python" ]]; then\n'
        '    py="$legacy_python"\n'
        "fi\n"
        '[[ -n "$py" ]] || { echo "[agent-index] selected runtime unavailable under $app_root" >&2; exit 126; }\n'
        'if [[ -f "$env_file" ]]; then\n'
        "    set -a\n"
        '    . "$env_file"\n'
        "    set +a\n"
        "fi\n"
        "unset PYTHONHOME PYTHONPATH\n"
        "export PYTHONUTF8=1\n"
        'export AGENT_INDEX_UV="$uv"\n'
        'cd -- "$app_root"\n'
        'if [[ "$mode" == engine ]]; then\n'
        '    set -- engine run "$@"\n'
        "else\n"
        '    set -- start "$@"\n'
        "fi\n"
        'exec "$py" -I -B -X utf8 -m agent_index "$@"\n'
    )


def _bridge_service_sh_shim(marker: str) -> str:
    """POSIX shim for retained ``~/.agent-bridge/bin/start-agent-bridge``."""
    return (
        "#!/usr/bin/env bash\n"
        f"# {marker}\n"
        "set -euo pipefail\n"
        'profile="${HOME:-${USERPROFILE:-}}"\n'
        'new_root="$profile/.copilot-extensions/apps/agent-bridge"\n'
        'export AGENT_BRIDGE_INSTALL_DIR="$new_root"\n'
        'export AGENT_BRIDGE_CONFIG_DIR="$new_root"\n'
        'export AGENT_BRIDGE_CONNECT_LOG="$new_root/logs/connect.log"\n'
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
        'cd -- "$new_root"\n'
        'exec "$py" -I -B -X utf8 -m agent_bridge start "$@"\n'
    )


def collect_service_targets(
    legacy_bin: Path, app: str, *, marker: str,
) -> list[tuple[Path, bytes, bool]]:
    """Collect retained service-entrypoint shim targets present under ``legacy_bin``."""
    targets: list[tuple[Path, bytes, bool]] = []
    if app == "agent-codespaces":
        ps1_dest = legacy_bin / "codespaces-owner.ps1"
        if ps1_dest.is_file() and not ps1_dest.is_symlink():
            targets.append((ps1_dest, codespaces_owner_ps1_shim(marker).encode("utf-8"), False))
        sh_dest = legacy_bin / "codespaces-owner.sh"
        if sh_dest.is_file() and not sh_dest.is_symlink():
            targets.append((
                sh_dest,
                _sh_service_entrypoint_shim(
                    marker, "agent-codespaces", "AGENT_CODESPACES_HOME",
                    ("agent_codespaces", "owner"), chdir_root=True,
                ).encode("utf-8"),
                True,
            ))
    elif app == "agent-logger":
        ps1_dest = legacy_bin / "session-sync-task.ps1"
        if ps1_dest.is_file() and not ps1_dest.is_symlink():
            existing = ps1_dest.read_text(encoding="utf-8", errors="replace")
            repo_lines = extract_logger_repo_config_lines(existing)
            targets.append((
                ps1_dest,
                logger_sync_task_ps1_shim(marker, repo_config_lines=repo_lines).encode("utf-8"),
                False,
            ))
        sh_dest = legacy_bin / "logger-sync.sh"
        if sh_dest.is_file() and not sh_dest.is_symlink():
            targets.append((
                sh_dest,
                _sh_service_entrypoint_shim(
                    marker, "agent-logger", "AGENT_LOGGER_HOME",
                    ("agent_logger.sync.engine",),
                ).encode("utf-8"),
                True,
            ))
    elif app == "agent-dispatch":
        ps1_dest = legacy_bin / "runtime-gate.ps1"
        if ps1_dest.is_file() and not ps1_dest.is_symlink():
            targets.append((ps1_dest, _dispatch_runtime_gate_ps1_shim(marker).encode("utf-8"), False))
        sh_dest = legacy_bin / "runtime-gate.sh"
        if sh_dest.is_file() and not sh_dest.is_symlink():
            targets.append((sh_dest, _dispatch_runtime_gate_sh_shim(marker).encode("utf-8"), True))
    elif app == "agent-index":
        ps1_dest = legacy_bin / "service-runtime.ps1"
        if ps1_dest.is_file() and not ps1_dest.is_symlink():
            targets.append((ps1_dest, _index_service_runtime_ps1_shim(marker).encode("utf-8"), False))
        sh_dest = legacy_bin / "service-runtime.sh"
        if sh_dest.is_file() and not sh_dest.is_symlink():
            targets.append((sh_dest, _index_service_runtime_sh_shim(marker).encode("utf-8"), True))
    elif app == "agent-bridge":
        sh_dest = legacy_bin / "start-agent-bridge"
        if sh_dest.is_file() and not sh_dest.is_symlink():
            targets.append((sh_dest, _bridge_service_sh_shim(marker).encode("utf-8"), True))
    return targets


def _legacy_runtime_launcher_guard_block(marker: str) -> str:
    return (
        f"# {marker}:guard-begin\n"
        "def _ce_guard_legacy_daemon():\n"
        "    import os as _ce_os\n"
        "    import stat as _ce_stat\n"
        "    import sys as _ce_sys\n"
        "    if _ce_os.environ.get('COPILOT_EXTENSIONS_CONTEXT', '').strip():\n"
        "        return\n"
        "    if _ce_os.environ.get('AGENT_RT_FOLLOW') == '0':\n"
        "        return\n"
        "    _args = list(_ce_sys.argv[1:])\n"
        "    if _args[:1] == ['--gui-runtime']:\n"
        "        _args = _args[1:]\n"
        "    if _args[:1] == ['--runtime-identity'] and len(_args) >= 2:\n"
        "        _args = _args[2:]\n"
        "    if (\n"
        "        len(_args) < 3\n"
        "        or _args[0] != '-m'\n"
        "        or _args[1] not in ('agent_worktrees', 'agent_worktrees.__main__')\n"
        "    ):\n"
        "        return\n"
        "    _rest = _args[2:]\n"
        "    if _rest[:1] == ['agent-worktrees']:\n"
        "        _rest = _rest[1:]\n"
        "    _norm = []\n"
        "    _i = 0\n"
        "    while _i < len(_rest):\n"
        "        _tok = _rest[_i]\n"
        "        if _tok == '--':\n"
        "            _norm.extend(_rest[_i:])\n"
        "            break\n"
        "        if _tok in ('-p', '--project'):\n"
        "            _i += 2\n"
        "            continue\n"
        "        if _tok == '--force-tty' or _tok.startswith('--project=') or (_tok.startswith('-p') and len(_tok) > 2):\n"
        "            _i += 1\n"
        "            continue\n"
        "        _norm.append(_tok)\n"
        "        _i += 1\n"
        "    if _norm and _norm[0].lower() in ('worktrees', 'worktree', 'agent-worktrees'):\n"
        "        _norm = _norm[1:]\n"
        "    if not _norm or _norm[0] not in (\n"
        "        'status-monitor',\n"
        "        'status-monitor-restart',\n"
        "        'status-monitor-reap-stale',\n"
        "        'status-updater',\n"
        "    ):\n"
        "        return\n"
        "    _verb = _norm[0]\n"
        "    _home = (\n"
        "        _ce_os.environ.get('USERPROFILE')\n"
        "        if _ce_os.name == 'nt'\n"
        "        else _ce_os.environ.get('HOME')\n"
        "    ) or _ce_os.path.expanduser('~')\n"
        "    _sel = _ce_os.path.join(_home, '.copilot-extensions', 'install-footprint')\n"
        "    try:\n"
        "        _st = _ce_os.lstat(_sel)\n"
        "        if (\n"
        "            not _ce_stat.S_ISREG(_st.st_mode)\n"
        "            or getattr(_st, 'st_file_attributes', 0) & 0x400\n"
        "            or _st.st_size > 64\n"
        "        ):\n"
        "            return\n"
        "        with open(_sel, 'rb') as _fh:\n"
        "            _val = _fh.read(9)\n"
        "    except OSError:\n"
        "        return\n"
        "    if _val in (b'new', b'new\\n', b'new\\r\\n'):\n"
        "        _ce_sys.stderr.write(\n"
        "            '[agent-worktrees] refused legacy ~/.agent-worktrees '\n"
        "            + _verb\n"
        "            + ' while install-footprint=new; ~/.copilot-extensions/apps/agent-worktrees '\n"
        "            + 'owns resident status production.\\n'\n"
        "        )\n"
        "        raise SystemExit(0)\n"
        "if __name__ == '__main__':\n"
        "    _ce_guard_legacy_daemon()\n"
        f"# {marker}:guard-end\n"
    )


def strip_legacy_runtime_launcher_wrapper(data: bytes, *, marker: str) -> bytes:
    """Recover original ``runtime_launcher.py`` bytes if already wrapped by this guard."""
    text = data.decode("utf-8")
    header = f"# {marker}\n"
    if text.startswith(header):
        text = text[len(header):]
    begin = f"# {marker}:guard-begin\n"
    end = f"# {marker}:guard-end\n"
    start_idx = text.find(begin)
    if start_idx != -1:
        end_idx = text.find(end, start_idx)
        if end_idx != -1:
            text = text[:start_idx] + text[end_idx + len(end):]
    return text.encode("utf-8")


def wrap_legacy_runtime_launcher(original_bytes: bytes, *, marker: str) -> bytes:
    """Wrap a legacy ``agent-worktrees`` ``runtime_launcher.py`` with a daemon-refusal guard.

    Preserves leading module docstrings and ``from __future__ import`` statements
    so Python ``-I -S -B`` execution stays valid for non-daemon invocations and
    rollback while refusing legacy ``status-monitor`` / ``status-updater`` launches
    whenever ``install-footprint`` selects ``new``.
    """
    clean = strip_legacy_runtime_launcher_wrapper(original_bytes, marker=marker)
    text = clean.decode("utf-8")
    lines = text.splitlines(keepends=True)
    idx = 0
    # Skip leading shebang, comments, blank lines, optional module docstring, and __future__ imports.
    seen_docstring = False
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        if not seen_docstring and (stripped.startswith('"""') or stripped.startswith("'''")):
            quote = stripped[:3]
            seen_docstring = True
            if stripped.count(quote) >= 2 and len(stripped) >= 6:
                idx += 1
                continue
            idx += 1
            while idx < len(lines) and quote not in lines[idx]:
                idx += 1
            if idx < len(lines):
                idx += 1
            continue
        if stripped.startswith("from __future__ import "):
            idx += 1
            continue
        break
    guard = _legacy_runtime_launcher_guard_block(marker)
    wrapped = f"# {marker}\n" + "".join(lines[:idx]) + guard + "".join(lines[idx:])
    return wrapped.encode("utf-8")
