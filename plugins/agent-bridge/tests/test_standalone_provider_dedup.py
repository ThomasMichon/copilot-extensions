"""Regression tests for active plugins superseding their own .standalone.json fallbacks (#17727)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from agent_bridge import provider_sources
from agent_bridge.provider_sources import scan_provider_registry


def _activation(root: Path, *, source: str) -> ActivationReport:
    name, marketplace = source.split("@", 1)
    decision = EntryDecision.active(
        ActivePlugin(
            source=source,
            name=name,
            marketplace=marketplace,
            root=root.resolve(),
            scopes=("global",),
        )
    )
    return ActivationReport(authority=ScanAuthority.COMPLETE, decisions={source: decision})


def _make_shim(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@echo off\r\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _make_plugin(
    root: Path,
    *,
    name: str,
    namespace: str,
    restricted: bool = False,
    marketplace: str = "copilot-extensions",
) -> tuple[str, Path]:
    source = f"{name}@{marketplace}"
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8"
    )
    template = root / "references" / "bridge-provider.json"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": source,
            "namespace": namespace,
            "restricted": restricted,
            "description": f"Plugin {name}",
        }),
        encoding="utf-8",
    )
    shim = _make_shim(root / "bin" / (f"{name}.cmd" if os.name == "nt" else name))
    return source, shim


@pytest.mark.parametrize("plugin_sorts_first", [False, True])
def test_active_plugin_supersedes_own_standalone_fallback_without_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plugin_sorts_first: bool,
) -> None:
    provider_sources.clear_provider_discovery_cache()
    if plugin_sorts_first:
        plugin_root = tmp_path / "a-plugins" / "agent-codespaces"
        bridge_cfg = tmp_path / "z-bridge"
    else:
        bridge_cfg = tmp_path / "a-bridge"
        plugin_root = tmp_path / "z-plugins" / "agent-codespaces"

    source, plugin_shim = _make_plugin(
        plugin_root, name="agent-codespaces", namespace="codespace",
    )
    standalone_bin = _make_shim(
        tmp_path
        / "local-bin"
        / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    providers_dir = bridge_cfg / "providers.d"
    providers_dir.mkdir(parents=True, exist_ok=True)
    (providers_dir / "agent-codespaces.standalone.json").write_text(
        json.dumps({
            "schema_version": 0,
            "namespace": "codespace",
            "restricted": False,
            "description": "Installed agent-codespaces application",
            "command": [str(standalone_bin)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setattr(
        provider_sources,
        "resolve_active_plugins",
        lambda **_: _activation(plugin_root, source=source),
    )

    report = scan_provider_registry(use_cache=False)

    assert list(report.manifests) == ["codespace"]
    winner = report.manifests["codespace"]
    assert winner.schema_version == 1
    assert winner.plugin == source
    assert winner.command == (str(plugin_shim.resolve()),)
    assert report.findings == ()
    provider_sources.clear_provider_discovery_cache()


@pytest.mark.parametrize(
    ("cmd_name", "fallback_restricted"),
    [
        ("custom-wrapper", False),
        ("agent-codespaces", True),
    ],
)
def test_standalone_fallback_with_foreign_command_or_restricted_mismatch_still_flags_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cmd_name: str,
    fallback_restricted: bool,
) -> None:
    provider_sources.clear_provider_discovery_cache()
    bridge_cfg = tmp_path / "a-bridge"
    plugin_root = tmp_path / "z-plugins" / "agent-codespaces"
    source, _ = _make_plugin(
        plugin_root, name="agent-codespaces", namespace="codespace", restricted=False,
    )
    fallback_bin = _make_shim(
        tmp_path / "local-bin" / (f"{cmd_name}.cmd" if os.name == "nt" else cmd_name)
    )
    providers_dir = bridge_cfg / "providers.d"
    providers_dir.mkdir(parents=True, exist_ok=True)
    (providers_dir / "agent-codespaces.standalone.json").write_text(
        json.dumps({
            "schema_version": 0,
            "namespace": "codespace",
            "restricted": fallback_restricted,
            "description": "Custom wrapper",
            "command": [str(fallback_bin)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setattr(
        provider_sources,
        "resolve_active_plugins",
        lambda **_: _activation(plugin_root, source=source),
    )

    report = scan_provider_registry(use_cache=False)

    reasons = {finding.reason for finding in report.findings}
    assert "duplicate" in reasons
    assert "legacy-unattributed" in reasons
    provider_sources.clear_provider_discovery_cache()


def test_standalone_only_install_keeps_serving_namespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_sources.clear_provider_discovery_cache()
    bridge_cfg = tmp_path / "bridge"
    standalone_bin = _make_shim(
        tmp_path
        / "local-bin"
        / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    providers_dir = bridge_cfg / "providers.d"
    providers_dir.mkdir(parents=True, exist_ok=True)
    (providers_dir / "agent-codespaces.standalone.json").write_text(
        json.dumps({
            "schema_version": 0,
            "namespace": "codespace",
            "restricted": False,
            "description": "Installed agent-codespaces application",
            "command": [str(standalone_bin)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setattr(
        provider_sources,
        "resolve_active_plugins",
        lambda **_: ActivationReport(authority=ScanAuthority.COMPLETE, decisions={}),
    )

    report = scan_provider_registry(use_cache=False)

    assert list(report.manifests) == ["codespace"]
    assert report.manifests["codespace"].command == (str(standalone_bin),)
    assert [finding.reason for finding in report.findings] == ["legacy-unattributed"]
    provider_sources.clear_provider_discovery_cache()
