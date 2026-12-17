"""Regression tests for promoted binstub recovery and pre-#16686 template compatibility."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_recovery_commands_admits_promoted_installer_payload_binstubs_and_refuses_foreign(
    tmp_path: Path,
) -> None:
    binding = _load(ROOT / "libs/payload-invocation/command_binding.py", "_test_cmd_binding_promoted")
    lifecycle = _load(ROOT / "libs/payload-invocation/command_lifecycle.py", "_test_cmd_lifecycle_promoted")
    commands = _load(ROOT / "libs/installer-engine/installer_engine_commands.py", "_test_ie_cmds_promoted")

    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    legacy_root = home / ".agent-bridge"
    legacy_root.mkdir(parents=True)

    # Frozen pre-#16686 incumbent source payload (missing newer installer_payload binstub template).
    source_payload = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-bridge"
    (source_payload / "scripts").mkdir(parents=True)
    installer_payload = ROOT / "plugins" / "agent-bridge"

    # Write current #16686 binstub emitted by installer_payload, referencing source_payload.
    templates = commands._templates(
        installer_payload, legacy_root, "agent-bridge", publisher_root=source_payload, home=home,
    )
    stub = local_bin / "agent-bridge"
    stub.write_text(templates["agent-bridge"][0], encoding="utf-8")

    # Simulate stale temp source.path left in deploy-manifest.json by an earlier staged install.
    (legacy_root / "deploy-manifest.json").write_text(
        json.dumps({
            "schema_version": 3,
            "service": "agent-bridge",
            "source": {"kind": "marketplace", "path": str(tmp_path / "ce-promoted-src-stale")},
        }),
        encoding="utf-8",
    )

    primitive = binding._load_primitive(installer_payload)
    arguments: dict[str, Any] = {
        "payload_root": source_payload,
        "installer_payload_root": installer_payload,
        "plugin_id": "agent-bridge",
        "legacy_root": legacy_root,
        "project_root": home,
        "environment": {"HOME": str(home), "USERPROFILE": str(home)},
    }

    # Admitted via installer_payload_root + source_payload publisher binding despite stale manifest path.
    lifecycle._recovery_commands(binding._rules(), primitive, arguments)

    # Unrecognized foreign global command MUST still be refused!
    stub.write_text("#!/usr/bin/env bash\necho foreign-command\n", encoding="utf-8")
    with pytest.raises(binding.CommandOwnershipConflict, match="Unrecognized global commands"):
        lifecycle._recovery_commands(binding._rules(), primitive, arguments)


@pytest.mark.parametrize(
    ("plugin", "stub_name", "legacy_marker"),
    [
        ("agent-vault", "agent-vault.ps1", "{ $env:AGENT_RT_ROOT = $_root; . $_resolver -TraceMode $TraceMode }"),
        ("agent-bridge", "agent-bridge", 'export AGENT_BRIDGE_INSTALL_DIR="$_root"'),
        ("agent-bridge", "agent-bridge.ps1", "$env:AGENT_BRIDGE_INSTALL_DIR = $_root"),
        ("agent-containers", "agent-containers", 'export AGENT_CONTAINERS_HOME="$_root"'),
        ("agent-containers", "agent-containers.ps1", "$env:AGENT_CONTAINERS_HOME = $_root"),
        ("agent-codespaces", "agent-codespaces", '_python="$(_resolve_python)"'),
        ("agent-logger", "agent-logger", '[ -n "$AGENT_RT_PY" ] && exec "$AGENT_RT_PY" -m agent_logger "$@"'),
    ],
)
def test_installer_engine_commands_retains_pre_footprint_follow_predecessors(
    tmp_path: Path, plugin: str, stub_name: str, legacy_marker: str,
) -> None:
    commands = _load(ROOT / "libs/installer-engine/installer_engine_commands.py", "_test_ie_cmds_pre16686")
    payload = ROOT / "plugins" / plugin
    root = tmp_path / f".{plugin}"
    templates = commands._templates(payload, root, plugin, publisher_root=payload, home=tmp_path)
    candidates = templates[stub_name]
    assert any(legacy_marker in candidate for candidate in candidates), (
        f"Missing pre-#16686 predecessor for {plugin}/{stub_name}"
    )


def test_agent_containers_deploy_manifest_records_staged_from_source_path() -> None:
    init_sh = (ROOT / "plugins/agent-containers/scripts/init.sh").read_text(encoding="utf-8")
    init_ps1 = (ROOT / "plugins/agent-containers/scripts/init.ps1").read_text(encoding="utf-8")
    assert '"path": "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"' in init_sh
    assert "if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }" in init_ps1
