"""Adapters exercise SSH's actual package-install section with offline settings."""
from __future__ import annotations

from test_codespaces_installer_bootstrap import Seed, _quote
from test_codespaces_installer_construction import _function
from test_ssh_installer_construction import install_section


def feed_program(seed: Seed, shell: str, reuse: bool) -> str:
    (seed.scripts.parent / "src/agent_ssh").mkdir(parents=True, exist_ok=True)
    libraries = (
        "agent_procutil", "dropin_registry", "ssh_manager", "venue_copilot", "zdd",
        "remote_login_shell", "fleet_contracts", "machine_transport", "plugin_resolve",
    )
    if shell == "bash":
        return (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            "_initialize_ssh_bootstrap Inspect\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\nPKG_SRC_DIR=\"$PLUGIN_DIR/src/agent_ssh\"\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
            f"VENV_DIR={_quote(seed.root / 'candidate', shell)}\n"
            'VENV_PYTHON="$SSH_BOOTSTRAP_PYTHON"\nFORCE=0\n'
            f"_RUNTIME_CONSTRUCTION_REUSE={int(reuse)}\n"
            "_versioned_slot_clean() { :; }\n_create_application_venv() { :; }\n"
            "_ok() { :; }\n_skip() { :; }\n_step() { :; }\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            + "\n".join(f'_resolve_{name}() {{ printf "%s" "$PLUGIN_DIR"; }}' for name in libraries)
            + "\n" + "\n".join(_function(seed, shell, name) for name in (
                "_bootstrap_python", "_ensure_uv_index", "_install_agent_ssh_package",
            )) + "\n"
            "invoke_uv_pip_install_resilient() {\n"
            ' local uv="$1" argument; shift; local arguments=()\n'
            ' printf "%s\\n" "$PWD" >"$FEED_INSTALL_CWD"\n'
            ' for argument do [[ "$argument" == --quiet ]] || arguments+=("$argument"); done\n'
            ' "$uv" --show-settings pip install "${arguments[@]}" >>"$FEED_INSTALL_PROOF" 2>&1\n'
            "}\n" + install_section(seed, shell)
            + 'printf "%s\\n" "${UV_DEFAULT_INDEX-__absent__}"\n'
        )
    resolvers = (
        "AgentProcutil", "DropinRegistry", "SshManager", "VenueCopilot", "Zdd",
        "RemoteLoginShell", "FleetContracts", "MachineTransport", "PluginResolve",
    )
    return (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
        f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
        "Initialize-SshBootstrap -Operation Inspect\n"
        f"$InstallDir={_quote(seed.root, shell)}\n$LocalBin=Join-Path $InstallDir 'tools'\n"
        f"$PluginDir={_quote(seed.scripts.parent, shell)}\n$PkgSrcDir=Join-Path $PluginDir 'src/agent_ssh'\n"
        f"$VenvDir={_quote(seed.root / 'candidate', shell)}\n"
        "$VenvPython=$script:SshInstallerSelection.Python\n"
        "$WheelProfile=''\n$Force=$false\n$Action='install'\n"
        f"$script:RuntimeConstructionReuse=${str(reuse).lower()}\n"
        f"function Ensure-Uv {{ {_quote(seed.uv, shell)} }}\n"
        "function Invoke-VersionedSlotClean {}\nfunction New-SshApplicationVenv { $true }\n"
        "function Remove-ConsoleTrampolines {}\n"
        "function Write-Ok {}\nfunction Write-Skip {}\nfunction Write-Step {}\n"
        "function Write-Fail { param($Message) throw $Message }\n"
        + "\n".join(f"function Resolve-{name} {{ $PluginDir }}" for name in resolvers)
        + "\n" + "\n".join(_function(seed, shell, name) for name in (
            "Get-BootstrapPython", "Ensure-UvIndex", "Install-AgentSshPackage",
        )) + "\n"
        "function Invoke-UvPipInstallResilient {\n"
        " param($UvCommand,$Arguments,$PayloadDirToScrub)\n"
        " [IO.File]::WriteAllText($env:FEED_INSTALL_CWD,(Get-Location).Path)\n"
        " $selected=@($Arguments | Where-Object { $_ -cne '--quiet' })\n"
        " $settings=& $UvCommand --show-settings pip install @selected 2>&1\n"
        " [IO.File]::AppendAllText($env:FEED_INSTALL_PROOF,($settings | Out-String))\n"
        " [pscustomobject]@{ExitCode=$LASTEXITCODE;Output=''}\n"
        "}\n" + install_section(seed, shell)
        + "if ($env:UV_DEFAULT_INDEX) { $env:UV_DEFAULT_INDEX } else { '__absent__' }\n"
    )
