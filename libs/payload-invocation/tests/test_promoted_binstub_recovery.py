"""Regression tests for promoted binstub recovery and pre-#16686 template compatibility."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pre_16686"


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


def test_recovery_commands_refuses_incomparable_ownership_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When incumbent owns an extra retired command not in incoming contents, unrecognized incoming commands must fail."""
    binding = _load(ROOT / "libs/payload-invocation/command_binding.py", "_test_cmd_binding_incomp")
    lifecycle = _load(ROOT / "libs/payload-invocation/command_lifecycle.py", "_test_cmd_lifecycle_incomp")

    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    legacy_root = home / ".agent-bridge"
    legacy_root.mkdir(parents=True)
    (local_bin / "agent-bridge").write_text("#!/usr/bin/env bash\necho owned\n", encoding="utf-8")
    (local_bin / "agent-bridge.ps1").write_text("Write-Output 'foreign'\n", encoding="utf-8")

    installer_payload = ROOT / "plugins" / "agent-bridge"
    primitive = binding._load_primitive(installer_payload)

    class _FakeInventory:
        def _plain(self, path: Path, *, file: bool = False) -> None:
            return None

        def profile_for(self, *_args: Any, **_kwargs: Any) -> Any:
            return types.SimpleNamespace(local_bin_entries=("agent-bridge", "agent-bridge.ps1"))

        def _local_bindings(self, *_args: Any, **_kwargs: Any) -> tuple[list[Path], set[str]]:
            # Incomparable with contents.keys() == {"agent-bridge", "agent-bridge.ps1"}:
            # recognizes an extra retired command while leaving agent-bridge.ps1 unowned.
            return [], {"agent-bridge", "retired-legacy-command"}

    monkeypatch.setattr(lifecycle, "_load_recovery_inventory", lambda *_args, **_kwargs: _FakeInventory())
    arguments: dict[str, Any] = {
        "payload_root": installer_payload,
        "installer_payload_root": installer_payload,
        "plugin_id": "agent-bridge",
        "legacy_root": legacy_root,
        "project_root": home,
        "environment": {"HOME": str(home), "USERPROFILE": str(home)},
    }

    with pytest.raises(binding.CommandOwnershipConflict, match="Unrecognized global commands"):
        lifecycle._recovery_commands(binding._rules(), primitive, arguments)


def test_recovery_commands_falls_through_broken_incumbent_inventory_to_valid_installer_payload(
    tmp_path: Path,
) -> None:
    """An unreadable/broken incumbent inventory must not block recovery via valid installer_payload_root."""
    binding = _load(ROOT / "libs/payload-invocation/command_binding.py", "_test_cmd_binding_broken_inc")
    lifecycle = _load(ROOT / "libs/payload-invocation/command_lifecycle.py", "_test_cmd_lifecycle_broken_inc")
    commands = _load(ROOT / "libs/installer-engine/installer_engine_commands.py", "_test_ie_cmds_broken_inc")

    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    legacy_root = home / ".agent-bridge"
    legacy_root.mkdir(parents=True)

    # Broken incumbent source_payload: has installer_engine_uninstall.py, but corrupt/raises on import.
    source_payload = home / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-bridge"
    (source_payload / "scripts").mkdir(parents=True)
    (source_payload / "scripts" / "installer_engine_uninstall.py").write_text(
        "raise ImportError('missing legacy footprint dependency')\n", encoding="utf-8",
    )
    installer_payload = ROOT / "plugins" / "agent-bridge"

    templates = commands._templates(
        installer_payload, legacy_root, "agent-bridge", publisher_root=source_payload, home=home,
    )
    stub = local_bin / "agent-bridge"
    stub.write_text(templates["agent-bridge"][0], encoding="utf-8")

    primitive = binding._load_primitive(installer_payload)
    arguments: dict[str, Any] = {
        "payload_root": source_payload,
        "installer_payload_root": installer_payload,
        "plugin_id": "agent-bridge",
        "legacy_root": legacy_root,
        "project_root": home,
        "environment": {"HOME": str(home), "USERPROFILE": str(home)},
    }

    # Falls through broken incumbent inventory and succeeds via installer_payload_root.
    lifecycle._recovery_commands(binding._rules(), primitive, arguments)

    # Still refuses unrecognized foreign global command even when incumbent fails to load.
    stub.write_text("#!/usr/bin/env bash\necho foreign-after-broken-incumbent\n", encoding="utf-8")
    with pytest.raises(binding.CommandOwnershipConflict, match="Unrecognized global commands"):
        lifecycle._recovery_commands(binding._rules(), primitive, arguments)


def test_command_binding_main_forwards_distinct_payload_and_source_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI main() must forward both --payload-root (installer) and --source-payload-root (incumbent) to lifecycle."""
    installer_payload = ROOT / "plugins" / "agent-bridge"
    source_payload = tmp_path / "incumbent" / "agent-bridge"
    source_payload.mkdir(parents=True)
    legacy_root = tmp_path / ".agent-bridge"
    legacy_root.mkdir()

    binding = _load(installer_payload / "scripts" / "command_binding.py", "_test_cmd_binding_cli_fwd")
    captured: dict[str, Any] = {}

    class _FakeLifecycle:
        def run_lifecycle(self, _rules: Any, _primitive: Any, command: Any, **kwargs: Any) -> int:
            captured["command"] = command
            captured.update(kwargs)
            return 0

    monkeypatch.setattr(binding, "_load_primitive", lambda _root: object())
    monkeypatch.setattr(binding, "_load_lifecycle", lambda: _FakeLifecycle())
    monkeypatch.setattr(
        sys, "argv", [
            "command_binding.py",
            "--payload-root", str(installer_payload),
            "--source-payload-root", str(source_payload),
            "--plugin-id", "agent-bridge",
            "--legacy-root", str(legacy_root),
            "--project-root", str(tmp_path),
            "--run-lifecycle",
            "--", "true",
        ],
    )

    assert binding.main() == 0
    assert captured["payload_root"] == source_payload
    assert captured["installer_payload_root"] == installer_payload
    assert captured["payload_root"] != captured["installer_payload_root"]


@pytest.mark.parametrize(
    ("plugin", "stub_name", "fixture_name"),
    [
        ("agent-vault", "agent-vault", "agent-vault.sh"),
        ("agent-vault", "agent-vault.ps1", "agent-vault.ps1"),
        ("agent-bridge", "agent-bridge", "agent-bridge.sh"),
        ("agent-bridge", "agent-bridge.ps1", "agent-bridge.ps1"),
        ("agent-containers", "agent-containers", "agent-containers.sh"),
        ("agent-containers", "agent-containers", "agent-containers-ps-bash.sh"),
        ("agent-containers", "agent-containers.ps1", "agent-containers.ps1"),
        ("agent-codespaces", "agent-codespaces", "agent-codespaces.sh"),
        ("agent-codespaces", "agent-codespaces.ps1", "agent-codespaces.ps1"),
        ("agent-logger", "agent-logger", "agent-logger.sh"),
        ("agent-logger", "agent-logger.ps1", "agent-logger.ps1"),
    ],
)
def test_owned_local_names_accepts_retained_pre_16686_binstubs_and_rejects_edits(
    tmp_path: Path, plugin: str, stub_name: str, fixture_name: str,
) -> None:
    commands = _load(ROOT / "libs/installer-engine/installer_engine_commands.py", "_test_ie_cmds_pre16686")
    payload = ROOT / "plugins" / plugin
    root = tmp_path / f".{plugin}"
    module = plugin.replace("-", "_")

    raw = (FIXTURES / fixture_name).read_text(encoding="utf-8")
    if stub_name.endswith(".ps1"):
        root_sub = str(root).replace("'", "''")
        pub_sub = str(payload).replace("'", "''")
    else:
        root_sub = root.as_posix()
        pub_sub = payload.as_posix()
    pre_body = raw.replace("__ROOT__", root_sub).replace("__PUBLISHER__", pub_sub)

    # Confirm the retained fixture is genuinely distinct from the current primary template.
    current_primary = commands._templates(
        payload, root, plugin, publisher_root=payload, home=tmp_path,
    )[stub_name][0]
    assert commands._text(pre_body) != commands._text(current_primary)

    # Exact retained pre-#16686 binstub is recognized as owned.
    owned = commands.owned_local_names(
        payload, root, module, {stub_name: pre_body}, publisher_root=payload, home=tmp_path,
    )
    assert owned == (stub_name,), f"Retained pre-#16686 fixture {fixture_name} was not owned"

    # Edited counterparts must remain unowned.
    edited = pre_body + "\n# local-user-edit\n"
    assert commands.owned_local_names(
        payload, root, module, {stub_name: edited}, publisher_root=payload, home=tmp_path,
    ) == ()


def test_agent_containers_deploy_manifest_records_staged_from_source_path() -> None:
    init_sh_path = ROOT / "plugins/agent-containers/scripts/init.sh"
    init_ps1_path = ROOT / "plugins/agent-containers/scripts/init.ps1"
    init_sh = init_sh_path.read_text(encoding="utf-8")
    init_ps1 = init_ps1_path.read_text(encoding="utf-8")
    assert '"path": "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"' in init_sh
    assert "$manifestSourcePath = if ($env:COPILOT_PLUGIN_STAGED_FROM) { $env:COPILOT_PLUGIN_STAGED_FROM } else { $PluginDir }" in init_ps1
    assert "path    = ($manifestSourcePath -replace '\\\\', '/')" in init_ps1
    assert "((if (" not in init_ps1

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell:
        parse_check = (
            f"$e=$null;$t=$null;"
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{str(init_ps1_path).replace(chr(39), chr(39)*2)}',[ref]$t,[ref]$e);"
            f"if($e.Count -gt 0){{$e|ForEach-Object{{Write-Error $_.Message}};exit 1}}"
        )
        res = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", parse_check],
            capture_output=True, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert res.returncode == 0, res.stdout + res.stderr
