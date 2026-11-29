"""Exercise MCP's actual dependency section with isolated offline settings."""
from __future__ import annotations

from test_codespaces_installer_bootstrap import Seed, _quote
from test_mcp_installer_bootstrap import _function
from test_mcp_installer_construction import install_section


def feed_program(seed: Seed, shell: str, reuse: bool) -> str:
    (seed.scripts.parent / "src/agent_mcp").mkdir(parents=True, exist_ok=True)
    if shell == "bash":
        return (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            "_initialize_mcp_bootstrap Inspect\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\nPKG_SRC_DIR=\"$PLUGIN_DIR/src/agent_mcp\"\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
            f"VENV_DIR={_quote(seed.root / 'candidate', shell)}\n"
            'VENV_PYTHON="$MCP_BOOTSTRAP_PYTHON"\nFORCE=0\nWHEEL_PROFILE=\'\'\nWHEEL_UV=\'\'\n'
            f"_RUNTIME_CONSTRUCTION_REUSE={int(reuse)}\n"
            "_versioned_slot_clean() { :; }\n_assert_source_runtime() { :; }\n"
            "_create_application_venv() { :; }\n"
            "_ok() { :; }\n_skip() { :; }\n_step() { :; }\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            + "\n".join(_function(seed, name, shell) for name in (
                "_bootstrap_python", "_ensure_uv_index",
            )) + "\n"
            "_install_mcp_package() {\n"
            ' local argument; local arguments=()\n'
            ' printf "%s\\n" "$PWD" >"$FEED_INSTALL_CWD"\n'
            ' for argument do [[ "$argument" == --quiet ]] || arguments+=("$argument"); done\n'
            ' "$UV_CMD" --show-settings pip install "${arguments[@]}" >>"$FEED_INSTALL_PROOF" 2>&1\n'
            "}\n" + install_section(seed, shell)
            + 'printf "%s\\n" "${UV_DEFAULT_INDEX-__absent__}"\n'
        )
    return (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
        "Initialize-McpBootstrap -Operation Inspect\n"
        f"$InstallDir={_quote(seed.root, shell)}\n$LocalBin=Join-Path $InstallDir 'tools'\n"
        f"$PluginDir={_quote(seed.scripts.parent, shell)}\n$PkgSrcDir=Join-Path $PluginDir 'src/agent_mcp'\n"
        f"$VenvDir={_quote(seed.root / 'candidate', shell)}\n"
        "$VenvPython=$script:McpInstallerSelection.Python\n"
        "$WheelProfile=''\n$Force=$false\n"
        f"$script:RuntimeConstructionReuse=${str(reuse).lower()}\n"
        "function Invoke-VersionedSlotClean {}\nfunction Assert-SourceRuntime {}\n"
        "function New-McpApplicationVenv { $true }\nfunction Remove-ConsoleTrampolines {}\n"
        "function Write-Ok {}\nfunction Write-Skip {}\nfunction Write-Step {}\n"
        "function Write-Fail { param($Message) throw $Message }\n"
        + "\n".join(_function(seed, name, shell) for name in (
            "Get-BootstrapPython", "Get-McpApplicationUv", "Ensure-UvIndex",
        )) + "\n"
        "function Install-McpPackage {\n"
        " param($Arguments)\n"
        " [IO.File]::WriteAllText($env:FEED_INSTALL_CWD,(Get-Location).Path)\n"
        " $selected=@('--python',$VenvPython)+@($Arguments | Where-Object { $_ -cne '--quiet' })\n"
        " $settings=& $uvPath --show-settings pip install @selected 2>&1\n"
        " [IO.File]::AppendAllText($env:FEED_INSTALL_PROOF,($settings | Out-String))\n"
        "}\n" + install_section(seed, shell)
        + "if ($env:UV_DEFAULT_INDEX) { $env:UV_DEFAULT_INDEX } else { '__absent__' }\n"
    )
