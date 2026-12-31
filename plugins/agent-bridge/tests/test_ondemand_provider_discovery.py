"""Strictly typed tests for cached on-demand active-plugin provider discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from agent_bridge import cold_store_sources, provider_sources
from agent_bridge.cold_store_sources import scan_cold_store_registry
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


def _make_provider_plugin(
    root: Path,
    *,
    name: str,
    marketplace: str = "copilot-extensions",
    rel_manifest: str,
    manifest_payload: dict[str, object],
    with_shim: bool = True,
) -> tuple[Path, Path | None]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8"
    )
    template = root / rel_manifest
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(json.dumps(manifest_payload), encoding="utf-8")
    shim: Path | None = None
    if with_shim:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        shim = bin_dir / (f"{name}.cmd" if os.name == "nt" else name)
        shim.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            shim.chmod(0o755)
    return template, shim


def test_namespace_provider_discovered_on_demand_deduped_and_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_sources.clear_provider_discovery_cache()
    plugin_root = tmp_path / "plugins" / "agent-codespaces"
    source = "agent-codespaces@copilot-extensions"
    template, shim = _make_provider_plugin(
        plugin_root,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        manifest_payload={
            "schema_version": 1,
            "plugin": source,
            "namespace": "codespace",
            "restricted": False,
            "description": "v1",
        },
    )
    assert shim is not None
    bridge_cfg = tmp_path / "bridge-cfg"
    bridge_cfg.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_DISCOVERY_CACHE_TTL_S", "60")

    calls = 0

    def fake_resolve() -> ActivationReport:
        nonlocal calls
        calls += 1
        return _activation(plugin_root, source=source)

    monkeypatch.setattr(provider_sources, "resolve_active_plugins", fake_resolve)

    # 1. Discovered directly from active plugin root with zero providers.d files, and cached.
    first = scan_provider_registry()
    second = scan_provider_registry()
    assert calls == 1
    assert second is first
    assert list(first.manifests) == ["codespace"]
    assert first.manifests["codespace"].command == (str(shim.resolve()),)
    assert first.manifests["codespace"].description == "v1"
    assert first.findings == ()

    # 2. Matching legacy providers.d drop-in deduplicates without error; live plugin metadata wins.
    dropins = bridge_cfg / "providers.d"
    dropins.mkdir(parents=True, exist_ok=True)
    (dropins / "agent-codespaces.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "plugin_root": str(plugin_root.resolve()),
                "namespace": "codespace",
                "command": [str(shim.resolve())],
                "description": "stale-legacy",
            }
        ),
        encoding="utf-8",
    )
    third = scan_provider_registry()
    assert calls == 2
    assert list(third.manifests) == ["codespace"]
    assert third.manifests["codespace"].description == "v1"
    assert not any(f.reason == "duplicate" for f in third.findings)

    # 3. Updating template mtime invalidates the cache immediately.
    template.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "namespace": "codespace",
                "restricted": False,
                "description": "v2-updated",
            }
        ),
        encoding="utf-8",
    )
    st = template.stat()
    os.utime(template, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    fourth = scan_provider_registry()
    assert calls == 3
    assert fourth.manifests["codespace"].description == "v2-updated"
    provider_sources.clear_provider_discovery_cache()


def test_cold_store_provider_discovered_on_demand_deduped_and_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cold_store_sources.clear_cold_store_discovery_cache()
    plugin_root = tmp_path / "plugins" / "agent-logger"
    source = "agent-logger@copilot-extensions"
    template, shim = _make_provider_plugin(
        plugin_root,
        name="agent-logger",
        rel_manifest="references/cold-store-provider.json",
        manifest_payload={
            "schema_version": 1,
            "plugin": source,
            "capability": "session-fetch",
            "description": "cold-v1",
        },
    )
    assert shim is not None
    bridge_cfg = tmp_path / "bridge-cfg"
    bridge_cfg.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_DISCOVERY_CACHE_TTL_S", "60")

    calls = 0

    def fake_resolve() -> ActivationReport:
        nonlocal calls
        calls += 1
        return _activation(plugin_root, source=source)

    monkeypatch.setattr(cold_store_sources, "resolve_active_plugins", fake_resolve)

    first = scan_cold_store_registry()
    second = scan_cold_store_registry()
    assert calls == 1
    assert second is first
    assert first.manifests["session-fetch"].command == (str(shim.resolve()),)
    assert first.manifests["session-fetch"].description == "cold-v1"
    assert first.findings == ()

    dropins = bridge_cfg / "cold-store-providers.d"
    dropins.mkdir(parents=True, exist_ok=True)
    (dropins / "agent-logger.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "plugin_root": str(plugin_root.resolve()),
                "capability": "session-fetch",
                "command": [str(shim.resolve())],
                "description": "",
            }
        ),
        encoding="utf-8",
    )
    third = scan_cold_store_registry()
    assert calls == 2
    assert list(third.manifests) == ["session-fetch"]
    assert third.manifests["session-fetch"].description == "cold-v1"
    assert not any(f.reason == "duplicate" for f in third.findings)

    template.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "capability": "session-fetch",
                "description": "cold-v2-updated",
            }
        ),
        encoding="utf-8",
    )
    st = template.stat()
    os.utime(template, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    fourth = scan_cold_store_registry()
    assert calls == 3
    assert fourth.manifests["session-fetch"].description == "cold-v2-updated"
    cold_store_sources.clear_cold_store_discovery_cache()


def test_unsupported_schema_version_rejected_previous_cache_and_indeterminate_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_sources.clear_provider_discovery_cache()
    plugin_root = tmp_path / "plugins" / "agent-codespaces"
    source = "agent-codespaces@copilot-extensions"
    template, _shim = _make_provider_plugin(
        plugin_root,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        manifest_payload={
            "schema_version": 2,
            "plugin": source,
            "namespace": "codespace",
        },
    )
    bridge_cfg = tmp_path / "bridge-cfg"
    bridge_cfg.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_DISCOVERY_CACHE_TTL_S", "60")

    # 1. Unsupported schema_version=2 is preserved and rejected instead of coerced to v1.
    bad_report = scan_provider_registry(
        activation_report=_activation(plugin_root, source=source),
        include_plugins=True,
    )
    assert bad_report.manifests == {}
    assert any(f.reason == "invalid-entry" for f in bad_report.findings)

    # 2. Callers passing `previous` reuse cached plugin sweep within TTL.
    template.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "namespace": "codespace",
                "description": "stable",
            }
        ),
        encoding="utf-8",
    )
    calls = 0

    def fake_resolve() -> ActivationReport:
        nonlocal calls
        calls += 1
        return _activation(plugin_root, source=source)

    monkeypatch.setattr(provider_sources, "resolve_active_plugins", fake_resolve)
    first = scan_provider_registry(previous={})
    second = scan_provider_registry(previous=first.entries)
    assert calls == 1
    assert list(second.manifests) == ["codespace"]

    # 3. Indeterminate activation does not admit unseen providers, while retaining prior ones.
    unseen_uncertain = scan_provider_registry(
        previous={},
        activation_report=ActivationReport(
            authority=ScanAuthority.INDETERMINATE,
            decisions=_activation(plugin_root, source=source).decisions,
        ),
        include_plugins=True,
    )
    assert unseen_uncertain.manifests == {}

    uncertain = scan_provider_registry(
        previous=first.entries,
        activation_report=ActivationReport(
            authority=ScanAuthority.INDETERMINATE, decisions={}
        ),
        include_plugins=True,
    )
    assert list(uncertain.manifests) == ["codespace"]
    assert any(f.status == "indeterminate" for f in uncertain.findings)
    provider_sources.clear_provider_discovery_cache()


def test_dual_root_provider_discovery_prefers_authoritative_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plugin_activation import ActivePluginRoot

    provider_sources.clear_provider_discovery_cache()
    global_root = tmp_path / "global" / "agent-codespaces"
    project_root = tmp_path / "project" / "agent-codespaces"
    source = "agent-codespaces@copilot-extensions"
    _make_provider_plugin(
        global_root,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        manifest_payload={
            "schema_version": 1,
            "plugin": source,
            "namespace": "codespace",
            "description": "global-provider",
        },
    )
    _make_provider_plugin(
        project_root,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        manifest_payload={
            "schema_version": 1,
            "plugin": source,
            "namespace": "codespace",
            "description": "project-provider",
        },
    )
    bridge_cfg = tmp_path / "bridge-cfg"
    bridge_cfg.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    dual_activation = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={
            source: EntryDecision.active(
                ActivePlugin(
                    source=source,
                    name="agent-codespaces",
                    marketplace="copilot-extensions",
                    root=project_root.resolve(),
                    scopes=("global", "project"),
                    roots=(
                        ActivePluginRoot(
                            root=global_root.resolve(),
                            scopes=("global",),
                            kind="installed",
                        ),
                        ActivePluginRoot(
                            root=project_root.resolve(),
                            scopes=("project",),
                            kind="project",
                        ),
                    ),
                )
            )
        },
    )
    report = scan_provider_registry(
        activation_report=dual_activation, include_plugins=True
    )
    assert list(report.manifests) == ["codespace"]
    assert report.manifests["codespace"].description == "project-provider"
    assert not any(f.reason == "duplicate" for f in report.findings)
    provider_sources.clear_provider_discovery_cache()


