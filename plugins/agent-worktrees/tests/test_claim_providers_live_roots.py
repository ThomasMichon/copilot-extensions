"""Strict regression tests for active live-root claim-provider discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from dropin_registry import EntryDecision, Finding, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin, ActivePluginRoot

from agent_worktrees import claim_providers as cp
from agent_worktrees import cleanup_task
from agent_worktrees import config as cfg
from agent_worktrees.claim_kinds_registry import PLUGINS_ROOT_ENV


def _write_manifest(plugin_root: Path, namespace: str, **fields: Any) -> Path:
    path = plugin_root / "claim-providers" / f"{namespace}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "namespace": namespace, **fields}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_binstub(plugin_root: Path, name: str, *, script: str = "print('{}')") -> Path:
    suffix = ".cmd" if os.name == "nt" else ""
    binstub = plugin_root / "bin" / f"{name}{suffix}"
    binstub.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        binstub.write_text(f"@echo off\r\n{script}\r\n", encoding="utf-8")
    else:
        binstub.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        binstub.chmod(0o755)
    return binstub


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.delenv(PLUGINS_ROOT_ENV, raising=False)
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.setattr(cfg, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    return home, copilot_home


def test_default_discovery_scans_directory_live_roots_without_installed_plugins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under install-footprint=new, ~/.copilot/installed-plugins may not exist
    at all and live plugin roots sit under main-marketplace/plugins/<plugin>
    (whose parent directory is 'plugins', not the marketplace name)."""
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)

    plugin_root = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    _write_binstub(plugin_root, "agent-dispatch")
    _write_manifest(
        plugin_root,
        "dispatch-task",
        status_command=["agent-dispatch"],
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )
    resolved_root = plugin_root.resolve()
    source = "agent-dispatch@copilot-extensions"
    active = ActivePlugin(
        source=source,
        name="agent-dispatch",
        marketplace="copilot-extensions",
        root=resolved_root,
        scopes=("project:sample",),
        roots=(ActivePluginRoot(root=resolved_root, scopes=("project:sample",), kind="directory"),),
    )

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={source: EntryDecision.active(active)},
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    assert not (copilot_home / "installed-plugins").exists()
    providers, findings = cp.discover_claim_providers()
    assert findings == ()
    assert set(providers) == {"dispatch-task"}
    provider = providers["dispatch-task"]
    assert provider.plugin == source
    assert provider.plugin_root == str(resolved_root)
    assert provider.status_command is not None
    assert provider.status_command[0].startswith(str(resolved_root))


def test_default_discovery_prefers_directory_root_over_installed_root_for_same_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When one plugin has both a directory live root and an installed live root,
    default discovery selects only the directory live root and emits no
    duplicate finding or fallback to the stale installed shim."""
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)

    dir_root = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    inst_root = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
    _write_binstub(dir_root, "agent-dispatch")
    _write_binstub(inst_root, "agent-dispatch")
    _write_manifest(dir_root, "dispatch-task", status_command=["agent-dispatch"])
    _write_manifest(inst_root, "dispatch-task", status_command=["agent-dispatch"])
    _write_manifest(inst_root, "stale-only", status_command=["agent-dispatch"])

    resolved_dir = dir_root.resolve()
    resolved_inst = inst_root.resolve()
    source = "agent-dispatch@copilot-extensions"
    active = ActivePlugin(
        source=source,
        name="agent-dispatch",
        marketplace="copilot-extensions",
        root=resolved_dir,
        scopes=("global", "project:sample"),
        roots=(
            ActivePluginRoot(root=resolved_inst, scopes=("project:sample",), kind="installed"),
            ActivePluginRoot(root=resolved_dir, scopes=("global",), kind="directory"),
        ),
    )

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={source: EntryDecision.active(active)},
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert findings == ()
    assert set(providers) == {"dispatch-task"}
    assert providers["dispatch-task"].plugin_root == str(resolved_dir)
    assert "stale-only" not in providers


def test_default_discovery_does_not_fallback_to_installed_root_when_directory_root_missing_binstub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)

    dir_root = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    inst_root = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
    _write_manifest(dir_root, "dispatch-task", status_command=["agent-dispatch"])
    _write_binstub(inst_root, "agent-dispatch")
    _write_manifest(inst_root, "dispatch-task", status_command=["agent-dispatch"])

    resolved_dir = dir_root.resolve()
    resolved_inst = inst_root.resolve()
    source = "agent-dispatch@copilot-extensions"
    active = ActivePlugin(
        source=source,
        name="agent-dispatch",
        marketplace="copilot-extensions",
        root=resolved_dir,
        scopes=("global",),
        roots=(
            ActivePluginRoot(root=resolved_dir, scopes=("global",), kind="directory"),
            ActivePluginRoot(root=resolved_inst, scopes=("project:legacy",), kind="installed"),
        ),
    )

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={source: EntryDecision.active(active)},
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert providers == {}
    assert len(findings) == 1
    assert findings[0].reason == "missing-target"


def test_default_discovery_keeps_cross_source_order_independent_of_root_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Directory precedence applies within one plugin source only; across
    different plugins, deterministic source ordering stays intact."""
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)

    root_a = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-codespaces"
    root_b = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-containers"
    _write_binstub(root_a, "agent-codespaces")
    _write_binstub(root_b, "agent-containers")
    _write_manifest(root_a, "shared-ns", status_command=["agent-codespaces"])
    _write_manifest(root_b, "shared-ns", status_command=["agent-containers"])

    src_a = "agent-codespaces@copilot-extensions"
    src_b = "agent-containers@copilot-extensions"

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                src_a: EntryDecision.active(
                    ActivePlugin(
                        source=src_a,
                        name="agent-codespaces",
                        marketplace="copilot-extensions",
                        root=root_a.resolve(),
                        scopes=("global",),
                        roots=(ActivePluginRoot(root=root_a.resolve(), scopes=("global",), kind="installed"),),
                    )
                ),
                src_b: EntryDecision.active(
                    ActivePlugin(
                        source=src_b,
                        name="agent-containers",
                        marketplace="copilot-extensions",
                        root=root_b.resolve(),
                        scopes=("global",),
                        roots=(ActivePluginRoot(root=root_b.resolve(), scopes=("global",), kind="directory"),),
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert providers["shared-ns"].plugin == src_a
    assert any(f.reason == "duplicate" and f.owner == src_b for f in findings)


def test_classify_rejects_root_resolving_to_different_live_root_when_pinned(tmp_path: Path) -> None:
    """Pinning expected_root prevents a directory root swapped to point at the
    same plugin's installed root from bypassing directory precedence."""
    dir_root = tmp_path / "dir-plugin"
    inst_root = tmp_path / "inst-plugin"
    _write_binstub(inst_root, "agent-dispatch")
    manifest_path = _write_manifest(inst_root, "dispatch-task", status_command=["agent-dispatch"])

    resolved_dir = dir_root.resolve()
    resolved_inst = inst_root.resolve()
    source = "agent-dispatch@copilot-extensions"
    report = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={
            source: EntryDecision.active(
                ActivePlugin(
                    source=source,
                    name="agent-dispatch",
                    marketplace="copilot-extensions",
                    root=resolved_dir,
                    scopes=("global",),
                    roots=(
                        ActivePluginRoot(root=resolved_dir, scopes=("global",), kind="directory"),
                        ActivePluginRoot(root=resolved_inst, scopes=("project:x",), kind="installed"),
                    ),
                )
            )
        },
    )

    decision = cp._classify(
        manifest_path,
        inst_root,
        report,
        expected_source=source,
        expected_root=resolved_dir,
    )
    assert decision.value is None
    assert decision.findings[0].reason == "identity-mismatch"


def test_default_discovery_handles_activation_oserror_and_indeterminate_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(tmp_path, monkeypatch)

    def raise_perm(**_kw: Any) -> ActivationReport:
        raise PermissionError("access denied reading settings")

    monkeypatch.setattr(cp, "resolve_active_plugins", raise_perm)
    providers, findings = cp.discover_claim_providers()
    assert providers == {}
    assert len(findings) == 1
    assert findings[0].status == "indeterminate"
    assert findings[0].target is None

    def indeterminate_report(**_kw: Any) -> ActivationReport:
        return ActivationReport(authority=ScanAuthority.INDETERMINATE, decisions={})

    monkeypatch.setattr(cp, "resolve_active_plugins", indeterminate_report)
    providers2, findings2 = cp.discover_claim_providers()
    assert providers2 == {}
    assert len(findings2) == 1
    assert findings2[0].status == "indeterminate"
    assert findings2[0].target is None


def test_default_discovery_emits_source_scoped_indeterminate_finding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _copilot_home = _isolate_home(tmp_path, monkeypatch)

    dispatch_root = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    _write_binstub(dispatch_root, "agent-dispatch")
    _write_manifest(dispatch_root, "dispatch-task", status_command=["agent-dispatch"])

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                "agent-dispatch@copilot-extensions": EntryDecision.active(
                    ActivePlugin(
                        source="agent-dispatch@copilot-extensions",
                        name="agent-dispatch",
                        marketplace="copilot-extensions",
                        root=dispatch_root.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=dispatch_root.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
                "efforts@copilot-extensions": EntryDecision.indeterminate(
                    Finding(
                        registry="plugin-activation",
                        entry="efforts@copilot-extensions",
                        status="indeterminate",
                        reason="entry-indeterminate",
                        owner="efforts@copilot-extensions",
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert set(providers) == {"dispatch-task"}
    assert len(findings) == 1
    assert findings[0].status == "indeterminate"
    assert findings[0].owner == "efforts@copilot-extensions"
    assert findings[0].target == "efforts@copilot-extensions"


def test_default_discovery_end_to_end_with_real_plugin_activation_directory_marketplace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end integration proof with the real plugin_activation resolver on
    a clean install-footprint=new layout (no ~/.copilot/installed-plugins)."""
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)
    suite_dir = home / ".copilot-extensions"
    suite_dir.mkdir(parents=True)
    (suite_dir / "install-footprint").write_text("new\n", encoding="utf-8")

    marketplace_dir = suite_dir / "main-marketplace"
    (marketplace_dir / ".github" / "plugin").mkdir(parents=True)
    (marketplace_dir / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "copilot-extensions",
                "plugins": [
                    {"name": "agent-dispatch", "source": "./plugins/agent-dispatch"},
                ],
            }
        ),
        encoding="utf-8",
    )
    plugin_root = marketplace_dir / "plugins" / "agent-dispatch"
    plugin_root.mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "agent-dispatch", "version": "1.0.0"}),
        encoding="utf-8",
    )
    _write_binstub(plugin_root, "agent-dispatch")
    _write_manifest(
        plugin_root,
        "dispatch-task",
        status_command=["agent-dispatch"],
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )

    copilot_home.mkdir(parents=True)
    (copilot_home / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {"agent-dispatch@copilot-extensions": True},
                "extraKnownMarketplaces": {
                    "copilot-extensions": {
                        "source": {
                            "source": "directory",
                            "path": str(marketplace_dir),
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert not (copilot_home / "installed-plugins").exists()
    providers, findings = cp.discover_claim_providers()
    assert findings == ()
    assert set(providers) == {"dispatch-task"}
    assert providers["dispatch-task"].plugin == "agent-dispatch@copilot-extensions"
    assert providers["dispatch-task"].plugin_root == str(plugin_root.resolve())


def test_default_discovery_scopes_scan_directory_indeterminate_findings_to_plugin_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an unrelated active plugin's claim-providers path is a regular file
    (making scan_directory emit an indeterminate finding without owner/target),
    the finding is scoped to that plugin so healthy Dispatch reconciliation is
    not blocked; the same failure on agent-dispatch still fails closed."""
    home, _copilot_home = _isolate_home(tmp_path, monkeypatch)

    dispatch_root = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    _write_binstub(dispatch_root, "agent-dispatch")
    _write_manifest(
        dispatch_root,
        "dispatch-local-task",
        status_command=["agent-dispatch", "--local"],
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )

    unrelated_root = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "efforts"
    unrelated_root.mkdir(parents=True)
    # Regular file at claim-providers/ makes scan_directory emit an unscoped
    # registry-indeterminate finding.
    (unrelated_root / "claim-providers").write_text("not-a-directory", encoding="utf-8")

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                "agent-dispatch@copilot-extensions": EntryDecision.active(
                    ActivePlugin(
                        source="agent-dispatch@copilot-extensions",
                        name="agent-dispatch",
                        marketplace="copilot-extensions",
                        root=dispatch_root.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=dispatch_root.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
                "efforts@copilot-extensions": EntryDecision.active(
                    ActivePlugin(
                        source="efforts@copilot-extensions",
                        name="efforts",
                        marketplace="copilot-extensions",
                        root=unrelated_root.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=unrelated_root.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert set(providers) == {"dispatch-local-task"}
    assert len(findings) == 1
    assert findings[0].status == "indeterminate"
    assert findings[0].owner == "efforts@copilot-extensions"
    assert findings[0].target == "efforts@copilot-extensions"

    verified, err = cleanup_task._verified_dispatch_providers()
    assert err is None
    assert verified is not None
    assert set(verified) == {"dispatch-local-task"}

    # Now a second agent-dispatch source with a non-directory claim-providers
    # path must fail closed even though the first marketplace is healthy.
    broken_dispatch_root = home / "other-marketplace" / "plugins" / "agent-dispatch"
    broken_dispatch_root.mkdir(parents=True)
    (broken_dispatch_root / "claim-providers").write_text("not-a-directory", encoding="utf-8")

    def fake_resolve_broken_dispatch(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                "agent-dispatch@copilot-extensions": EntryDecision.active(
                    ActivePlugin(
                        source="agent-dispatch@copilot-extensions",
                        name="agent-dispatch",
                        marketplace="copilot-extensions",
                        root=dispatch_root.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=dispatch_root.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
                "agent-dispatch@other-marketplace": EntryDecision.active(
                    ActivePlugin(
                        source="agent-dispatch@other-marketplace",
                        name="agent-dispatch",
                        marketplace="other-marketplace",
                        root=broken_dispatch_root.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=broken_dispatch_root.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve_broken_dispatch)
    verified2, err2 = cleanup_task._verified_dispatch_providers()
    assert verified2 is None
    assert err2 is not None
    assert "indeterminate" in err2


def test_default_discovery_preserves_inactive_activation_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inactive activation decisions (e.g. root-ambiguous or missing-target)
    preserve their source-scoped diagnostic findings instead of disappearing."""
    _isolate_home(tmp_path, monkeypatch)

    ambiguous_src = "agent-dispatch@copilot-extensions"
    missing_src = "agent-codespaces@copilot-extensions"

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                ambiguous_src: EntryDecision.inactive(
                    Finding(
                        registry="plugin-activation",
                        entry="/copilot/settings.json",
                        status="inactive",
                        reason="root-ambiguous",
                        target="/root-a, /root-b",
                        owner=ambiguous_src,
                    )
                ),
                missing_src: EntryDecision.inactive(
                    Finding(
                        registry="plugin-activation",
                        entry="/copilot/settings.json",
                        status="inactive",
                        reason="missing-target",
                        target=missing_src,
                        owner=missing_src,
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert providers == {}
    by_owner = {f.owner: f for f in findings}
    assert set(by_owner) == {ambiguous_src, missing_src}
    assert by_owner[ambiguous_src].registry == cp.REGISTRY_NAME
    assert by_owner[ambiguous_src].reason == "root-ambiguous"
    assert by_owner[missing_src].registry == cp.REGISTRY_NAME
    assert by_owner[missing_src].reason == "missing-target"


def test_default_discovery_retains_not_enabled_for_disabled_legacy_without_shadowing_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled legacy plugins under ~/.copilot/installed-plugins still report
    not-enabled diagnostics, while a stale legacy copy of an active directory
    plugin is skipped with zero duplicate or identity-mismatch findings."""
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)

    # Active plugin via directory marketplace, plus a stale legacy installed copy.
    active_dir = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    stale_legacy = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
    _write_binstub(active_dir, "agent-dispatch")
    _write_manifest(active_dir, "dispatch-task", status_command=["agent-dispatch"])
    _write_binstub(stale_legacy, "agent-dispatch")
    _write_manifest(stale_legacy, "dispatch-task", status_command=["agent-dispatch"])

    # Disabled legacy plugin absent from activation.decisions.
    disabled_legacy = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-codespaces"
    _write_binstub(disabled_legacy, "agent-codespaces")
    _write_manifest(disabled_legacy, "codespace", status_command=["agent-codespaces"])

    active_src = "agent-dispatch@copilot-extensions"

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                active_src: EntryDecision.active(
                    ActivePlugin(
                        source=active_src,
                        name="agent-dispatch",
                        marketplace="copilot-extensions",
                        root=active_dir.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=active_dir.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert set(providers) == {"dispatch-task"}
    assert providers["dispatch-task"].plugin_root == str(active_dir.resolve())
    assert len(findings) == 1
    assert findings[0].reason == "not-enabled"
    assert "agent-codespaces@copilot-extensions" in (findings[0].detail or "")


def test_disabled_legacy_dispatch_scan_error_does_not_block_healthy_active_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disabled legacy agent-dispatch@other-marketplace with a non-directory
    claim-providers path retains an inactive diagnostic rather than emitting
    activation uncertainty that blocks healthy active Dispatch reconciliation."""
    home, copilot_home = _isolate_home(tmp_path, monkeypatch)

    active_dir = home / ".copilot-extensions" / "main-marketplace" / "plugins" / "agent-dispatch"
    _write_binstub(active_dir, "agent-dispatch")
    _write_manifest(
        active_dir,
        "dispatch-local-task",
        status_command=["agent-dispatch", "--local"],
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )

    disabled_dispatch = (
        copilot_home / "installed-plugins" / "other-marketplace" / "agent-dispatch"
    )
    disabled_dispatch.mkdir(parents=True)
    (disabled_dispatch / "claim-providers").write_text("not-a-directory", encoding="utf-8")

    active_src = "agent-dispatch@copilot-extensions"

    def fake_resolve(**_kw: Any) -> ActivationReport:
        return ActivationReport(
            authority=ScanAuthority.COMPLETE,
            decisions={
                active_src: EntryDecision.active(
                    ActivePlugin(
                        source=active_src,
                        name="agent-dispatch",
                        marketplace="copilot-extensions",
                        root=active_dir.resolve(),
                        scopes=("global",),
                        roots=(
                            ActivePluginRoot(
                                root=active_dir.resolve(),
                                scopes=("global",),
                                kind="directory",
                            ),
                        ),
                    )
                ),
            },
        )

    monkeypatch.setattr(cp, "resolve_active_plugins", fake_resolve)

    providers, findings = cp.discover_claim_providers()
    assert set(providers) == {"dispatch-local-task"}
    assert len(findings) == 1
    assert findings[0].status == "inactive"
    assert findings[0].owner == "agent-dispatch@other-marketplace"

    verified, err = cleanup_task._verified_dispatch_providers()
    assert err is None
    assert verified is not None
    assert set(verified) == {"dispatch-local-task"}
