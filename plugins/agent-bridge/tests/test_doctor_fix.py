"""Regression tests for ``agent-bridge doctor --fix`` stale drop-in remediation (#17793)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from agent_bridge import cold_store_sources, provider_sources
from agent_bridge.doctor_remediation import prune_stale_provider_dropins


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
    rel_manifest: str,
    payload: dict[str, object],
    marketplace: str = "copilot-extensions",
) -> tuple[str, Path, Path]:
    source = f"{name}@{marketplace}"
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8"
    )
    template = root / rel_manifest
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(json.dumps(payload), encoding="utf-8")
    shim = _make_shim(root / "bin" / (f"{name}.cmd" if os.name == "nt" else name))
    return source, template, shim


def _activation(plugins: list[tuple[str, Path]]) -> ActivationReport:
    decisions: dict[str, EntryDecision[ActivePlugin]] = {}
    for source, root in plugins:
        name, marketplace = source.split("@", 1)
        decisions[source] = EntryDecision.active(
            ActivePlugin(
                source=source,
                name=name,
                marketplace=marketplace,
                root=root.resolve(),
                scopes=("global",),
            )
        )
    return ActivationReport(authority=ScanAuthority.COMPLETE, decisions=decisions)


def test_doctor_fix_prunes_identity_mismatch_and_superseded_v1_dropins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    bridge_cfg = tmp_path / "apps" / "agent-bridge"
    prov_dir = bridge_cfg / "providers.d"
    cold_dir = bridge_cfg / "cold-store-providers.d"
    prov_dir.mkdir(parents=True)
    cold_dir.mkdir(parents=True)

    # Live main-marketplace plugin roots
    live_cs = tmp_path / "main-marketplace" / "plugins" / "agent-codespaces"
    cs_source, cs_template, cs_shim = _make_plugin(
        live_cs,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "namespace": "codespace",
            "restricted": False,
            "description": "Live codespaces",
        },
    )
    live_disp = tmp_path / "main-marketplace" / "plugins" / "agent-dispatch"
    disp_source, disp_template, disp_shim = _make_plugin(
        live_disp,
        name="agent-dispatch",
        rel_manifest="references/bridge-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-dispatch@copilot-extensions",
            "namespace": "dispatch",
            "restricted": False,
            "description": "Live dispatch",
        },
    )
    live_log = tmp_path / "main-marketplace" / "plugins" / "agent-logger"
    log_source, log_template, log_shim = _make_plugin(
        live_log,
        name="agent-logger",
        rel_manifest="references/cold-store-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-logger@copilot-extensions",
            "capability": "session-fetch",
            "description": "Live logger",
        },
    )

    # Legacy installed-plugins roots (old footprint)
    old_cs = tmp_path / "installed-plugins" / "agent-codespaces"
    old_cs_shim = _make_shim(
        old_cs / "bin" / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    old_disp = tmp_path / "installed-plugins" / "agent-dispatch"
    old_disp_shim = _make_shim(
        old_disp / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")
    )
    old_log = tmp_path / "installed-plugins" / "agent-logger"
    old_log_shim = _make_shim(
        old_log / "bin" / ("agent-logger.cmd" if os.name == "nt" else "agent-logger")
    )

    # Stale drop-ins inside providers.d and cold-store-providers.d
    stale_cs = prov_dir / "agent-codespaces.json"
    stale_cs.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(old_cs.resolve()),
            "namespace": "codespace",
            "command": [str(old_cs_shim)],
        }),
        encoding="utf-8",
    )
    stale_disp = prov_dir / "agent-dispatch.json"
    stale_disp.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": disp_source,
            "plugin_root": str(live_disp.resolve()),
            "namespace": "dispatch",
            "command": [str(old_disp_shim)],
        }),
        encoding="utf-8",
    )
    stale_log = cold_dir / "agent-logger.json"
    stale_log.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": log_source,
            "plugin_root": str(old_log.resolve()),
            "capability": "session-fetch",
            "command": [str(old_log_shim)],
        }),
        encoding="utf-8",
    )
    # Matching standalone fallback must be preserved (schema v0)
    standalone_bin = _make_shim(
        tmp_path
        / "local-bin"
        / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    standalone_cs = prov_dir / "agent-codespaces.standalone.json"
    standalone_cs.write_text(
        json.dumps({
            "schema_version": 0,
            "namespace": "codespace",
            "restricted": False,
            "command": [str(standalone_bin)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)

    activation = _activation([
        (cs_source, live_cs),
        (disp_source, live_disp),
        (log_source, live_log),
    ])

    result = prune_stale_provider_dropins(activation_resolver=lambda **_: activation)

    assert set(result.providers_removed) == {str(stale_cs), str(stale_disp)}
    assert result.cold_store_removed == (str(stale_log),)
    assert not stale_cs.exists()
    assert not stale_disp.exists()
    assert not stale_log.exists()
    # Active plugin templates and standalone schema-0 fallback stay untouched
    assert cs_template.exists()
    assert disp_template.exists()
    assert log_template.exists()
    assert standalone_cs.exists()
    # Clean post-fix reports with live plugin shims active
    assert result.provider_report.findings == ()
    assert result.cold_store_report.findings == ()
    assert result.provider_report.manifests["codespace"].command == (str(cs_shim.resolve()),)
    assert result.provider_report.manifests["dispatch"].command == (str(disp_shim.resolve()),)
    assert result.cold_store_report.manifests["session-fetch"].command == (str(log_shim.resolve()),)


def test_doctor_fix_preserves_unattributed_foreign_and_indeterminate_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    bridge_cfg = tmp_path / "apps" / "agent-bridge"
    prov_dir = bridge_cfg / "providers.d"
    cold_dir = bridge_cfg / "cold-store-providers.d"
    prov_dir.mkdir(parents=True)
    cold_dir.mkdir(parents=True)

    custom_bin = _make_shim(tmp_path / "bin" / ("custom.cmd" if os.name == "nt" else "custom"))
    unattributed = prov_dir / "custom.json"
    unattributed.write_text(
        json.dumps({"schema_version": 0, "namespace": "custom", "command": [str(custom_bin)]}),
        encoding="utf-8",
    )

    live_cs = tmp_path / "main-marketplace" / "plugins" / "agent-codespaces"
    cs_source, _, _ = _make_plugin(
        live_cs,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "namespace": "codespace",
            "restricted": False,
        },
    )
    old_cs = tmp_path / "installed-plugins" / "agent-codespaces"
    old_cs_shim = _make_shim(
        old_cs / "bin" / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    stale_cs = prov_dir / "agent-codespaces.json"
    stale_cs.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(old_cs.resolve()),
            "namespace": "codespace",
            "command": [str(old_cs_shim)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)

    # Indeterminate activation must remove nothing (fail closed)
    indeterminate = ActivationReport(authority=ScanAuthority.INDETERMINATE, decisions={})
    res_indet = prune_stale_provider_dropins(activation_resolver=lambda **_: indeterminate)
    assert res_indet.providers_removed == ()
    assert stale_cs.exists()
    assert unattributed.exists()

    # Complete activation removes only the stale v1 drop-in, never the schema-0 custom entry
    complete = _activation([(cs_source, live_cs)])
    res_ok = prune_stale_provider_dropins(activation_resolver=lambda **_: complete)
    assert res_ok.providers_removed == (str(stale_cs),)
    assert not stale_cs.exists()
    assert unattributed.exists()


def test_cmd_doctor_fix_json_emits_removed_and_exits_zero_when_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from agent_bridge import config_cli, doctor_remediation

    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    bridge_cfg = tmp_path / "apps" / "agent-bridge"
    prov_dir = bridge_cfg / "providers.d"
    cold_dir = bridge_cfg / "cold-store-providers.d"
    prov_dir.mkdir(parents=True)
    cold_dir.mkdir(parents=True)

    live_cs = tmp_path / "main-marketplace" / "plugins" / "agent-codespaces"
    cs_source, _, _ = _make_plugin(
        live_cs,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "namespace": "codespace",
            "restricted": False,
        },
    )
    old_cs = tmp_path / "installed-plugins" / "agent-codespaces"
    old_cs_shim = _make_shim(
        old_cs / "bin" / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    stale_cs = prov_dir / "agent-codespaces.json"
    stale_cs.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(old_cs.resolve()),
            "namespace": "codespace",
            "command": [str(old_cs_shim)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    activation = _activation([(cs_source, live_cs)])
    monkeypatch.setattr(
        doctor_remediation, "resolve_active_plugins", lambda **_: activation,
    )

    args = argparse.Namespace(json=True, fix=True)
    config_cli._cmd_doctor(args)
    payload = json.loads(capsys.readouterr().out)
    assert payload["fixed"] is True
    assert payload["removed"] == [str(stale_cs)]
    assert payload["cold_store_removed"] == []
    assert payload["findings"] == []
    assert payload["cold_store_findings"] == []
    assert payload["active"] == ["codespace"]
