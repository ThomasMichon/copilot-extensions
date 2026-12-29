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
    assert payload["dry_run"] is False
    assert payload["removed"] == [str(stale_cs)]
    assert payload["cold_store_removed"] == []
    assert payload["findings"] == []
    assert payload["cold_store_findings"] == []
    assert payload["active"] == ["codespace"]


def test_doctor_fix_preserves_inactive_identity_mismatch_without_live_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dropin_registry import Finding

    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    bridge_cfg = tmp_path / "apps" / "agent-bridge"
    prov_dir = bridge_cfg / "providers.d"
    cold_dir = bridge_cfg / "cold-store-providers.d"
    prov_dir.mkdir(parents=True)
    cold_dir.mkdir(parents=True)

    broken_cs = tmp_path / "broken-plugins" / "agent-codespaces"
    broken_cs_shim = _make_shim(
        broken_cs / "bin" / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    )
    cs_dropin = prov_dir / "agent-codespaces.json"
    cs_dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "plugin_root": str(broken_cs.resolve()),
            "namespace": "codespace",
            "command": [str(broken_cs_shim)],
        }),
        encoding="utf-8",
    )

    broken_log = tmp_path / "broken-plugins" / "agent-logger"
    broken_log_shim = _make_shim(
        broken_log / "bin" / ("agent-logger.cmd" if os.name == "nt" else "agent-logger")
    )
    log_dropin = cold_dir / "agent-logger.json"
    log_dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": "agent-logger@copilot-extensions",
            "plugin_root": str(broken_log.resolve()),
            "capability": "session-fetch",
            "command": [str(broken_log_shim)],
        }),
        encoding="utf-8",
    )

    inactive_activation = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={
            "agent-codespaces@copilot-extensions": EntryDecision.inactive(
                Finding(
                    registry="plugin-activation",
                    entry=str(broken_cs),
                    status="inactive",
                    reason="identity-mismatch",
                    detail="plugin.json name mismatch",
                )
            ),
            "agent-logger@copilot-extensions": EntryDecision.inactive(
                Finding(
                    registry="plugin-activation",
                    entry=str(broken_log),
                    status="inactive",
                    reason="identity-mismatch",
                    detail="plugin.json name mismatch",
                )
            ),
        },
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)

    result = prune_stale_provider_dropins(activation_resolver=lambda **_: inactive_activation)

    assert result.providers_removed == ()
    assert result.cold_store_removed == ()
    assert cs_dropin.exists()
    assert log_dropin.exists()


def test_doctor_fix_skips_candidate_replaced_between_collection_and_unlink(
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
    dropin = prov_dir / "agent-codespaces.json"
    dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(old_cs.resolve()),
            "namespace": "codespace",
            "command": [str(old_cs_shim)],
        }),
        encoding="utf-8",
    )

    replacement_payload = json.dumps({
        "schema_version": 0,
        "namespace": "codespace",
        "command": [str(old_cs_shim)],
        "description": "concurrently replaced standalone",
    })

    def replace_atomically() -> None:
        tmp_file = prov_dir / ".agent-codespaces.json.tmp"
        tmp_file.write_text(replacement_payload, encoding="utf-8")
        os.replace(tmp_file, dropin)

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)

    activation = _activation([(cs_source, live_cs)])
    result = prune_stale_provider_dropins(
        activation_resolver=lambda **_: activation,
        before_unlink=replace_atomically,
    )

    assert result.providers_removed == ()
    assert dropin.exists()
    assert dropin.read_text(encoding="utf-8") == replacement_payload


def test_doctor_fix_dry_run_previews_without_deleting_files(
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

    args = argparse.Namespace(json=True, fix=True, dry_run=True)
    with pytest.raises(SystemExit) as exc_info:
        config_cli._cmd_doctor(args)
    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["fixed"] is False
    assert payload["dry_run"] is True
    assert payload["removed"] == []
    assert payload["would_remove"] == [str(stale_cs)]
    assert stale_cs.exists()


def test_doctor_fix_respects_env_override_rejects_float_schema_and_rescans_when_already_gone(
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

    live_cs = tmp_path / "main-marketplace" / "plugins" / "agent-codespaces"
    cs_source, _, cs_shim = _make_plugin(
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
    # 1. With AGENT_BRIDGE_PROVIDERS_DIR set, walk_plugins is disabled, so an
    # active valid v1 drop-in pointing to the live root must NOT be deleted.
    active_dropin = prov_dir / "agent-codespaces.json"
    active_dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(live_cs.resolve()),
            "namespace": "codespace",
            "command": [str(cs_shim)],
        }),
        encoding="utf-8",
    )
    # 2. Float schema_version (1.0) is invalid and must NOT be treated as schema v1.
    float_dropin = prov_dir / "float-schema.json"
    float_dropin.write_text(
        json.dumps({
            "schema_version": 1.0,
            "plugin": cs_source,
            "plugin_root": str(live_cs.resolve()),
            "namespace": "codespace",
            "command": [str(cs_shim)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(prov_dir))
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    activation = _activation([(cs_source, live_cs)])

    res_override = prune_stale_provider_dropins(activation_resolver=lambda **_: activation)
    assert res_override.providers_removed == ()
    assert active_dropin.exists()
    assert float_dropin.exists()

    # 3. Without override, float_dropin still stays untouched; if another process
    # removes a stale candidate before unlink, doctor --fix still rescans cleanly.
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    float_dropin.unlink()
    active_dropin.unlink()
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

    res_raced = prune_stale_provider_dropins(
        activation_resolver=lambda **_: activation,
        before_unlink=lambda: stale_cs.unlink(),
    )
    assert res_raced.providers_removed == ()
    assert res_raced.provider_report.findings == ()


def test_doctor_fix_preserves_plugin_templates_under_references_override_and_reports_unlink_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from agent_bridge import config_cli, doctor_remediation

    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    # 1. Even if AGENT_BRIDGE_PROVIDERS_DIR points directly at a plugin's
    # references/ dir containing bridge-provider.json with a stale plugin_root,
    # doctor --fix must never delete a provider template.
    live_cs = tmp_path / "main-marketplace" / "plugins" / "agent-codespaces"
    cs_source, _, cs_shim = _make_plugin(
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
    template_path = old_cs / "references" / "bridge-provider.json"
    template_path.parent.mkdir(parents=True, exist_ok=True)
    template_path.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(old_cs.resolve()),
            "namespace": "codespace",
            "command": [str(old_cs_shim)],
        }),
        encoding="utf-8",
    )

    bridge_cfg = tmp_path / "apps" / "agent-bridge"
    (bridge_cfg / "cold-store-providers.d").mkdir(parents=True)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(template_path.parent))
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    activation = _activation([(cs_source, live_cs)])

    res_tmpl = prune_stale_provider_dropins(activation_resolver=lambda **_: activation)
    assert res_tmpl.providers_removed == ()
    assert template_path.exists()

    # 2. A non-ENOENT unlink error reports failed paths, sets fixed=False, and exits 1.
    prov_dir = bridge_cfg / "providers.d"
    prov_dir.mkdir(parents=True, exist_ok=True)
    stale_cs = prov_dir / "agent-codespaces.json"
    stale_cs.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(live_cs.resolve()),
            "namespace": "codespace",
            "command": [str(cs_shim)],
        }),
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setattr(
        doctor_remediation, "resolve_active_plugins", lambda **_: activation,
    )
    orig_unlink = Path.unlink

    def deny_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == stale_cs:
            raise PermissionError("access denied")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    with pytest.raises(SystemExit) as exc_info:
        config_cli._cmd_doctor(argparse.Namespace(json=True, fix=True, dry_run=False))
    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["fixed"] is False
    assert payload["removed"] == []
    assert payload["failed"] == [{"path": str(stale_cs), "error": "access denied"}]
    assert stale_cs.exists()


def test_doctor_fix_preserves_dropin_when_foreign_plugin_also_claims_target(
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

    # Foreign plugin sorts BEFORE own plugin template on both registries
    foreign_prov_root = tmp_path / "a-foreign-marketplace" / "plugins" / "foreign-cs"
    foreign_prov_src, _, _ = _make_plugin(
        foreign_prov_root,
        name="foreign-cs",
        marketplace="other-market",
        rel_manifest="references/bridge-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "foreign-cs@other-market",
            "namespace": "codespace",
            "restricted": False,
        },
    )
    own_prov_root = tmp_path / "z-main-marketplace" / "plugins" / "agent-codespaces"
    own_prov_src, _, own_prov_shim = _make_plugin(
        own_prov_root,
        name="agent-codespaces",
        rel_manifest="references/bridge-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "namespace": "codespace",
            "restricted": False,
        },
    )
    own_prov_dropin = prov_dir / "agent-codespaces.json"
    own_prov_dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": own_prov_src,
            "plugin_root": str(own_prov_root.resolve()),
            "namespace": "codespace",
            "command": [str(own_prov_shim)],
        }),
        encoding="utf-8",
    )

    foreign_cold_root = tmp_path / "a-foreign-marketplace" / "plugins" / "foreign-log"
    foreign_cold_src, _, _ = _make_plugin(
        foreign_cold_root,
        name="foreign-log",
        marketplace="other-market",
        rel_manifest="references/cold-store-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "foreign-log@other-market",
            "capability": "session-fetch",
        },
    )
    own_cold_root = tmp_path / "z-main-marketplace" / "plugins" / "agent-logger"
    own_cold_src, _, own_cold_shim = _make_plugin(
        own_cold_root,
        name="agent-logger",
        rel_manifest="references/cold-store-provider.json",
        payload={
            "schema_version": 1,
            "plugin": "agent-logger@copilot-extensions",
            "capability": "session-fetch",
        },
    )
    own_cold_dropin = cold_dir / "agent-logger.json"
    own_cold_dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": own_cold_src,
            "plugin_root": str(own_cold_root.resolve()),
            "capability": "session-fetch",
            "command": [str(own_cold_shim)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    activation = _activation([
        (foreign_prov_src, foreign_prov_root),
        (own_prov_src, own_prov_root),
        (foreign_cold_src, foreign_cold_root),
        (own_cold_src, own_cold_root),
    ])

    result = prune_stale_provider_dropins(activation_resolver=lambda **_: activation)

    assert result.providers_removed == ()
    assert result.cold_store_removed == ()
    assert own_prov_dropin.exists()
    assert own_cold_dropin.exists()


@pytest.mark.parametrize(
    ("cmd_name", "fallback_restricted"),
    [
        ("custom-wrapper", False),
        ("agent-codespaces", True),
    ],
)
def test_doctor_fix_preserves_dropin_when_standalone_has_foreign_command_or_restricted_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cmd_name: str,
    fallback_restricted: bool,
) -> None:
    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    bridge_cfg = tmp_path / "a-bridge"
    prov_dir = bridge_cfg / "providers.d"
    cold_dir = bridge_cfg / "cold-store-providers.d"
    prov_dir.mkdir(parents=True)
    cold_dir.mkdir(parents=True)

    live_cs = tmp_path / "z-main-marketplace" / "plugins" / "agent-codespaces"
    cs_source, _, cs_shim = _make_plugin(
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
    own_dropin = prov_dir / "agent-codespaces.json"
    own_dropin.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": cs_source,
            "plugin_root": str(live_cs.resolve()),
            "namespace": "codespace",
            "command": [str(cs_shim)],
        }),
        encoding="utf-8",
    )
    fallback_bin = _make_shim(
        tmp_path / "local-bin" / (f"{cmd_name}.cmd" if os.name == "nt" else cmd_name)
    )
    (prov_dir / "agent-codespaces.standalone.json").write_text(
        json.dumps({
            "schema_version": 0,
            "namespace": "codespace",
            "restricted": fallback_restricted,
            "command": [str(fallback_bin)],
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    activation = _activation([(cs_source, live_cs)])

    result = prune_stale_provider_dropins(activation_resolver=lambda **_: activation)

    assert result.providers_removed == ()
    assert own_dropin.exists()
