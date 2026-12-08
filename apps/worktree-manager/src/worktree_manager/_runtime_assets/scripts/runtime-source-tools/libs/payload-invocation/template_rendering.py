"""Expand command templates with direct or prepared uv launch substitutions."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any


APPLICATION_SOURCE_SCHEMA = "copilot-extensions.application-source"
_APPLICATION_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
# Mirrors tools/runtime_application_project.py root_binding(); a test keeps them equal.
_APPLICATION_ROOT_ENVIRONMENTS = {
    "worktree-manager": "WORKTREE_MANAGER_ROOT",
    "agent-worktrees": "AGENT_WORKTREES_ROOT",
    "agent-bridge": "AGENT_BRIDGE_INSTALL_DIR",
    "agent-mcp": "AGENT_MCP_INSTALL_DIR",
    "agent-dispatch": "AGENT_DISPATCH_INSTALL_DIR",
    "agent-dispatch-service": "AGENT_DISPATCH_INSTALL_DIR",
    "agent-index-engine": "AGENT_INDEX_ENGINE_HOME",
}

# Legacy payload launchers hand off to the selected new-footprint slot only when
# ~/.copilot-extensions/install-footprint says exactly "new", no installation
# context or foreign root is in force, and the slot launcher already exists.
# Piped PowerShell input additionally requires a slot launcher that declares it
# forwards that input; an older slot keeps the call on the legacy path.
# Anything unexpected falls through to the unchanged legacy path.
# Mirrors PIPELINE_INPUT_CAPABILITY in libs/installer-engine/runtime_application_binstubs.py;
# a test keeps them equal.
SLOT_PIPELINE_INPUT_CAPABILITY = "# launcher-capability: pipeline-input/v1"
_APP_ROUTE_PIPELINE_GUARD = (
    " -and\n"
    "                        (-not ($MyInvocation.ExpectingInput -and $MyInvocation.Line) -or\n"
    "                            [IO.File]::ReadAllText($_appCandidate).Contains(\n"
    f"                                '{SLOT_PIPELINE_INPUT_CAPABILITY}'))"
)
_APP_ROUTE_POWERSHELL = r"""$_appRoute = ''
try {
    $_appTrim = [char[]]@('\', '/')
    $_appHome = [string]$(if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME })
    $_appHome = $_appHome.TrimEnd($_appTrim)
    $_appAgentHome = ([string]$env:AGENT_HOME).TrimEnd($_appTrim)
    if ($_appHome -and -not $env:COPILOT_EXTENSIONS_CONTEXT -and (
        -not $_appAgentHome -or
        [StringComparer]::OrdinalIgnoreCase.Equals($_appAgentHome, $_appHome)
    )) {
        $_appSuite = Join-Path $_appHome '.copilot-extensions'
        $_appApps = Join-Path $_appSuite 'apps'
        $_appRoot = Join-Path $_appApps '<<APP>>'
        $_appRootEnv = ([string]$env:<<ROOT_ENV>>).TrimEnd($_appTrim)
        $_appSuiteInfo = [IO.DirectoryInfo]::new($_appSuite)
        $_appSelectorInfo = [IO.FileInfo]::new((Join-Path $_appSuite 'install-footprint'))
        $_appMarketplaces = [IO.DirectoryInfo]::new((Join-Path $_appSuite 'marketplaces'))
        if (
            (-not $_appRootEnv -or
                [StringComparer]::OrdinalIgnoreCase.Equals($_appRootEnv, $_appRoot)) -and
            $_appSuiteInfo.Exists -and
            -not ($_appSuiteInfo.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
            $_appSelectorInfo.Exists -and
            -not ($_appSelectorInfo.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
            $_appSelectorInfo.Length -le 5 -and
            ([int]($_appMarketplaces.Attributes)) -eq -1
        ) {
            $_appSelector = [Text.Encoding]::ASCII.GetString(
                [IO.File]::ReadAllBytes($_appSelectorInfo.FullName)
            )
            if ($_appSelector -ceq 'new' -or $_appSelector -ceq "new`n" -or
                $_appSelector -ceq "new`r`n") {
                $_appVersion = [IO.File]::ReadAllText(
                    (Join-Path $_appRoot 'current-version')
                ).Trim()
                if ($_appVersion -cmatch '^[0-9][0-9A-Za-z._+-]*$') {
                    $_appCandidate = Join-Path (Join-Path (Join-Path $_appRoot 'versions') $_appVersion) ($_command + '.ps1')
                    $_appPayload = $_payloadRoot.TrimEnd($_appTrim) + [IO.Path]::DirectorySeparatorChar
                    $_appPrefix = $_appApps + [IO.Path]::DirectorySeparatorChar
                    if ([IO.File]::Exists($_appCandidate) -and
                        -not $_appPayload.StartsWith($_appPrefix, [StringComparison]::OrdinalIgnoreCase)<<PIPELINE_GUARD>>) {
                        $_appRoute = $_appCandidate
                    }
                }
            }
        }
    }
} catch {
    $_appRoute = ''
}
if ($_appRoute) {
    if ($env:COPILOT_EXTENSIONS_BOOT_TRACE) {
        [Console]::Error.WriteLine(
            "::boot-trace:: plugin=$_plugin phase=app-route t=$([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) path=$_appRoute"
        )
    }
<<CLEAR_PAYLOAD_ENV>>    $ErrorActionPreference = 'Continue'
    $_appPriorRoot = $env:<<ROOT_ENV>>
    $env:<<ROOT_ENV>> = $_appRoot
    try {
<<INVOKE>>    } finally {
        $env:<<ROOT_ENV>> = $_appPriorRoot
    }
    exit $LASTEXITCODE
}

"""

_APP_ROUTE_POSIX = r"""_app_route=""
_app_cr=""
# Builtin reads keep frequent launches free of helper processes. A marker is one
# token line ending in LF, CRLF or EOF. Shell reads cannot observe NUL bytes;
# only a line ending outside the token alphabet spends a subshell to spell CR.
_app_read() {
    _app_line=""
    _app_lf=""
    _app_more=""
    {
        if IFS= read -r _app_line; then _app_lf=1; fi
        if IFS= read -r _app_more || [ -n "$_app_more" ]; then _app_lf=""; _app_line="?"; fi
    } 2>/dev/null < "$1" || :
    case "$_app_line" in
        *[!0-9A-Za-z._+-])
            if [ -n "$_app_lf" ]; then
                [ -n "$_app_cr" ] || _app_cr="$(printf '\r')"
                _app_line="${_app_line%"$_app_cr"}"
            fi
            ;;
    esac
    case "$_app_line" in
        *[!0-9A-Za-z._+-]*) _app_line="" ;;
    esac
}
_app_home="${HOME:-}"
_app_home="${_app_home%/}"
_app_agent_home="${AGENT_HOME:-}"
_app_agent_home="${_app_agent_home%/}"
_app_suite="$_app_home/.copilot-extensions"
_app_root="$_app_suite/apps/<<APP>>"
_app_root_env="${<<ROOT_ENV>>:-}"
_app_root_env="${_app_root_env%/}"
_app_selector="$_app_suite/install-footprint"
if [ -n "$_app_home" ] && [ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ] \
    && { [ -z "$_app_agent_home" ] || [ "$_app_agent_home" = "$_app_home" ]; } \
    && { [ -z "$_app_root_env" ] || [ "$_app_root_env" = "$_app_root" ]; } \
    && [ -d "$_app_suite" ] && [ ! -L "$_app_suite" ] \
    && [ -f "$_app_selector" ] && [ ! -L "$_app_selector" ] \
    && [ ! -e "$_app_suite/marketplaces" ] && [ ! -L "$_app_suite/marketplaces" ] \
    && _app_read "$_app_selector" && [ "$_app_line" = new ]; then
    _app_read "$_app_root/current-version"
    _app_version="$_app_line"
    case "$_app_version" in
        ""|[!0-9]*|*[!0-9A-Za-z._+-]*) ;;
        *)
            _app_candidate="$_app_root/versions/$_app_version/$_command.sh"
            case "$_payload_root/" in
                "$_app_suite/apps/"*) ;;
                *)
                    if [ -f "$_app_candidate" ] && [ -x "$_app_candidate" ]; then
                        _app_route="$_app_candidate"
                    fi
                    ;;
            esac
            ;;
    esac
fi
if [ -n "$_app_route" ]; then
    if [ -n "${COPILOT_EXTENSIONS_BOOT_TRACE:-}" ]; then
        printf '::boot-trace:: plugin=%s phase=app-route t=%s path=%s\n' \
            "$_plugin" "$(_boot_trace_ms)" "$_app_route" >&2
    fi
<<CLEAR_PAYLOAD_ENV>>    <<ROOT_ENV>>="$_app_root"
    export <<ROOT_ENV>>
    exec "$_app_route" "$@"
fi

"""


def application_root_environment(name: str) -> str:
    return _APPLICATION_ROOT_ENVIRONMENTS.get(name, name.upper().replace("-", "_") + "_HOME")


def load_application(manifest: Path) -> str | None:
    path = manifest.parent / "application-source.json"
    if not path.is_file():
        return None
    try:
        source = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: cannot load application source: {exc}") from exc
    name = source.get("name") if isinstance(source, dict) else None
    if (
        not isinstance(source, dict)
        or source.get("schema") != APPLICATION_SOURCE_SCHEMA
        or source.get("version") != 1
        or not isinstance(name, str)
        or not _APPLICATION_NAME.fullmatch(name)
    ):
        raise ValueError(f"{path}: invalid application source")
    return name


def _app_route(data: dict[str, Any], *, powershell: bool) -> str:
    application = data.get("application")
    if application is None:
        return ""
    payload_env = str(data.get("payloadRootEnv") or "")
    pipeline = bool(data.get("powershellPipelineInput"))
    if powershell:
        clear = (
            f"    Remove-Item Env:{payload_env} -ErrorAction SilentlyContinue\n"
            if payload_env else ""
        )
        invoke = (
            "        if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
            "            (Get-Variable input -ValueOnly) | & $_appRoute @args\n"
            "        } else {\n"
            "            & $_appRoute @args\n"
            "        }\n"
            if pipeline
            else "        & $_appRoute @args\n"
        )
        block = _APP_ROUTE_POWERSHELL
    else:
        clear = f"    unset {payload_env}\n" if payload_env else ""
        invoke = ""
        block = _APP_ROUTE_POSIX
    return (
        block.replace("<<APP>>", application)
        .replace("<<ROOT_ENV>>", application_root_environment(application))
        .replace("<<CLEAR_PAYLOAD_ENV>>", clear)
        .replace("<<INVOKE>>", invoke)
        .replace("<<PIPELINE_GUARD>>", _APP_ROUTE_PIPELINE_GUARD if pipeline else "")
    )


def app_route_values(data: dict[str, Any]) -> dict[str, str]:
    """Return the legacy launcher hand-off blocks for a declared application."""
    return {
        "APP_ROUTE_POWERSHELL": _app_route(data, powershell=True),
        "APP_ROUTE_POSIX": _app_route(data, powershell=False),
    }


def template_values(uv: bool) -> dict[str, str]:
    """Return launch substitutions while retaining legacy direct defaults."""
    values = {
        "POSIX_SHELL_OPTIONS": "eu",
        "UV_RUNTIME_PRELUDE_POSIX": "",
        "UV_RUNTIME_PRELUDE_POWERSHELL": "",
        "UV_RUNTIME_FINALLY_POWERSHELL": "",
        "PREPARED_RUNTIME_POSIX": "",
        "PREPARED_RUNTIME_POWERSHELL": "",
        "RUNTIME_PYTHON_POSIX": '"$AGENT_RT_PY"',
        "CACHE_PYTHON_POWERSHELL": "$Python",
        "RUNTIME_PYTHON_POWERSHELL": "$_py",
        "RUNTIME_ARGUMENTS_POWERSHELL": "@args",
        "PROVISIONED_PYTHON_POWERSHELL": "$_provisionedPy",
    }
    if uv:
        uv_arguments = (
            "run --no-project --no-config --no-env-file --no-python-downloads "
            "--managed-python --python"
        )
        values.update({
            "POSIX_SHELL_OPTIONS": "u",
            "RUNTIME_PYTHON_POSIX": f'"$_uv" {uv_arguments} "$AGENT_RT_PY" python',
            "CACHE_PYTHON_POWERSHELL": f"$_uv {uv_arguments} $Python python",
            "RUNTIME_PYTHON_POWERSHELL": f"$_uv {uv_arguments} $_py python",
            "RUNTIME_ARGUMENTS_POWERSHELL": "@_uvForwardedArguments",
            "PROVISIONED_PYTHON_POWERSHELL": f"$_uv {uv_arguments} $_provisionedPy python",
            "UV_RUNTIME_PRELUDE_POSIX": (
                "unset UV_PYTHON UV_PYTHON_PREFERENCE UV_MANAGED_PYTHON UV_NO_MANAGED_PYTHON "
                "VIRTUAL_ENV CONDA_PREFIX UV_WORKING_DIR UV_WORKING_DIRECTORY UV_ISOLATED UV_ENV_FILE "
                "UV_PROJECT UV_FROZEN UV_LOCKED UV_NO_SYNC UV_CONFIG_FILE\n"
                "_uv=\"$(command -v uv 2>/dev/null || true)\"\n"
                "case \"$_uv\" in /*) [ -x \"$_uv\" ] || _uv='' ;; *) _uv='' ;; esac\n"
                "if [ -z \"$_uv\" ]; then\n"
                "    printf 'uv is unavailable; prepare the command prerequisites before launch.\\n' >&2\n"
                "    exit 127\nfi\n"
            ),
            "UV_RUNTIME_PRELUDE_POWERSHELL": (
                "$_savedUvEnvironment = @{}\n"
                "foreach ($key in @('UV_PYTHON', 'UV_PYTHON_PREFERENCE', 'UV_MANAGED_PYTHON', "
                "'UV_NO_MANAGED_PYTHON', 'VIRTUAL_ENV', 'CONDA_PREFIX', 'UV_WORKING_DIR', "
                "'UV_WORKING_DIRECTORY', 'UV_ISOLATED', 'UV_ENV_FILE', "
                "'UV_PROJECT', 'UV_FROZEN', 'UV_LOCKED', 'UV_NO_SYNC', 'UV_CONFIG_FILE')) {\n"
                "    $_savedUvEnvironment[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')\n"
                "}\n"
                "try {\n"
                "foreach ($key in $_savedUvEnvironment.Keys) {\n"
                "    # Older CLR versions cannot restore empty values; leave those untouched.\n"
                "    if ([Environment]::Version.Major -ge 9 -or $_savedUvEnvironment[$key] -cne '') {\n"
                "        [Environment]::SetEnvironmentVariable($key, [NullString]::Value, 'Process')\n"
                "    }\n"
                "}\n"
                "$_uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source\n"
                "if (-not $_uv) {\n"
                "    [Console]::Error.WriteLine('uv is unavailable; prepare the command prerequisites before launch.')\n"
                "    exit 127\n}\n"
                "$_uvForwardedArguments = @($args)\n"
                "$_nativeArgumentMode = Get-Variable PSNativeCommandArgumentPassing -ErrorAction SilentlyContinue\n"
                "if ($null -eq $_nativeArgumentMode -or $_nativeArgumentMode.Value -eq 'Legacy') {\n"
                "    # Windows PowerShell counts escaped quotes when deciding whether to wrap an argument.\n"
                "    $_nativeQuoteReplacement = if ($PSVersionTable.PSVersion.Major -lt 6) { '$1$1\"\"' } else { '$1$1\\\"' }\n"
                "    $_uvForwardedArguments = @($args | ForEach-Object {\n"
                "        if ($_ -and $_ -notmatch '[\\s\"]') { $_ }\n"
                "        else { '\"' + [regex]::Replace([regex]::Replace($_, '(\\\\*)\"', $_nativeQuoteReplacement), '(\\\\+)$', '$1$1') + '\"' }\n"
                "    })\n"
                "}\n"
                "# Keep a literal stop-parsing marker as data, including when arguments are splatted.\n"
                "for ($_index = 0; $_index -lt $_uvForwardedArguments.Count; $_index++) {\n"
                "    if ($_uvForwardedArguments[$_index] -ceq '--%') {\n"
                "        $_uvForwardedArguments[$_index] = [Text.StringBuilder]::new('--%')\n"
                "    }\n"
                "}\n"
            ),
            "UV_RUNTIME_FINALLY_POWERSHELL": (
                "\n} finally {\n"
                "    foreach ($key in $_savedUvEnvironment.Keys) {\n"
                "        if ([Environment]::Version.Major -ge 9 -or $_savedUvEnvironment[$key] -cne '') {\n"
                "            $value = $_savedUvEnvironment[$key]\n"
                "            if ($null -eq $value) { $value = [NullString]::Value }\n"
                "            [Environment]::SetEnvironmentVariable($key, $value, 'Process')\n"
                "        }\n"
                "    }\n"
                "}"
            ),
            "PREPARED_RUNTIME_POSIX": (
                "printf '[%s] runtime is not prepared; run the owning scripts/install.sh install.\\n' \"$_command\" >&2\n"
                "exit 1\n"
            ),
            "PREPARED_RUNTIME_POWERSHELL": (
                "[Console]::Error.WriteLine(\"[$_command] runtime is not prepared; run the owning scripts/install.ps1 install.\")\n"
                "exit 1\n"
            ),
        })
    return values


def bootstrap_values(uv: bool, catalog_gate: str) -> dict[str, str]:
    """Return native bootstrap selection substitutions for command catalogs."""
    return {
        "CATALOG_PYTHON_POSIX": (
            'py="$(bash "$self_root/scripts/_bootstrap_python/select.sh")" || {\n'
            "    printf '%s\\n' '{}'\n"
            "    exit 0\n"
            "}\n"
            if uv else 'py="$(command -v python3 || command -v python || true)"\n'
        ),
        "CATALOG_GATE_POWERSHELL": (
            "$catalogGate = Join-Path $selfRoot "
            f"'{catalog_gate.replace('/', chr(92))}'\n"
            + (
                "$python = & (Join-Path $selfRoot 'scripts\\_bootstrap_python\\select.ps1')\n"
                if uv else (
                    "$python = Get-Command python -ErrorAction SilentlyContinue\n"
                    "if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }\n"
                    "$python = if ($python) { $python.Source } else { $null }\n"
                )
            )
            + "if (-not $python) { Write-Output '{}'; exit 0 }\n"
            "& $python -B -E -X utf8 $catalogGate --check "
            "--cwd (Get-Location).Path *> $null\n"
            "if ($LASTEXITCODE -ne 0) { Write-Output '{}'; exit 0 }\n"
            if catalog_gate else ""
        ),
    }


def render(
    template: str, values: dict[str, str], uv: bool, *,
    bootstrap_uv: bool = False, catalog_gate: str = "",
) -> str:
    """Expand the closed token table and seal an in-process catalog digest."""
    values.update(template_values(uv))
    values.update(bootstrap_values(bootstrap_uv, catalog_gate))
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace(f"@@{key}@@", value)
    digest_placeholder = "@@CATALOG_FILE_SHA256@@"
    if digest_placeholder in rendered:
        unsigned = rendered.replace(digest_placeholder, "")
        rendered = rendered.replace(
            digest_placeholder,
            hashlib.sha256(unsigned.encode("utf-8")).hexdigest(),
        )
    remaining = sorted(set(re.findall(r"@@[A-Z_]+@@", rendered)))
    if remaining:
        raise ValueError(f"unresolved template fields: {', '.join(remaining)}")
    return rendered
