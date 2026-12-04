"""Strictly typed tests for cached on-demand active-plugin registrar discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from agent_dispatch import registrar_registry
from agent_dispatch.registrar_registry import scan_registrar_registry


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


def test_registrar_discovers_active_plugin_on_demand_dedups_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registrar_registry.clear_registrar_discovery_cache()
    root = tmp_path / "agent-ssh"
    root.mkdir()
    (root / "plugin.json").write_text(
        json.dumps({"name": "agent-ssh", "version": "1.2.3"}), encoding="utf-8"
    )
    decl_dir = root / "references" / "agent-dispatch" / "registrar"
    decl_dir.mkdir(parents=True)
    decl_path = decl_dir / "ssh-companion.json"
    decl_path.write_text(json.dumps({"name": "ssh-companion-v1"}), encoding="utf-8")

    source = "agent-ssh@copilot-extensions"
    install_root = tmp_path / "dispatch-install"
    install_root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.delenv("AGENT_DISPATCH_REGISTRAR_DROPINS_DIR", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_DISCOVERY_CACHE_TTL_S", "60")

    calls = 0

    def fake_resolve() -> ActivationReport:
        nonlocal calls
        calls += 1
        return _activation(root, source=source)

    monkeypatch.setattr(registrar_registry, "resolve_active_plugins", fake_resolve)

    # 1. Discovered without any registrar.d drop-in and cached on repeat calls.
    first = scan_registrar_registry()
    second = scan_registrar_registry()
    assert calls == 1
    assert second is first
    assert [d.declaration.name for d in first.declarations] == ["ssh-companion-v1"]
    assert first.findings == ()

    # 2. Legacy registrar.d manifest for the same plugin/root deduplicates cleanly.
    dropins = install_root / "registrar.d"
    dropins.mkdir(parents=True, exist_ok=True)
    (dropins / "agent-ssh-copilot-extensions.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "plugin_root": str(root),
                "registrar": "references/agent-dispatch/registrar",
            }
        ),
        encoding="utf-8",
    )
    third = scan_registrar_registry()
    assert calls == 2
    assert [d.declaration.name for d in third.declarations] == ["ssh-companion-v1"]
    assert not any(f.reason == "duplicate" for f in third.findings)

    # 3. Editing a declaration file invalidates the report cache immediately.
    decl_path.write_text(json.dumps({"name": "ssh-companion-v2"}), encoding="utf-8")
    st = decl_path.stat()
    os.utime(decl_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    fourth = scan_registrar_registry()
    assert fourth is not third
    assert calls == 3
    assert [d.declaration.name for d in fourth.declarations] == ["ssh-companion-v2"]
    registrar_registry.clear_registrar_discovery_cache()


def test_registrar_dual_roots_previous_cache_and_indeterminate_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plugin_activation import ActivePluginRoot

    registrar_registry.clear_registrar_discovery_cache()
    global_root = tmp_path / "global" / "agent-ssh"
    project_root = tmp_path / "project" / "agent-ssh"
    for r, decl_name in ((global_root, "global-companion"), (project_root, "project-companion")):
        r.mkdir(parents=True)
        (r / "plugin.json").write_text(
            json.dumps({"name": "agent-ssh", "version": "1.2.3"}), encoding="utf-8"
        )
        d = r / "references" / "agent-dispatch" / "registrar"
        d.mkdir(parents=True)
        (d / "companion.json").write_text(json.dumps({"name": decl_name}), encoding="utf-8")

    source = "agent-ssh@copilot-extensions"
    dual_activation = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={
            source: EntryDecision.active(
                ActivePlugin(
                    source=source,
                    name="agent-ssh",
                    marketplace="copilot-extensions",
                    root=project_root.resolve(),
                    scopes=("global", "project"),
                    roots=(
                        ActivePluginRoot(root=global_root.resolve(), scopes=("global",), kind="installed"),
                        ActivePluginRoot(root=project_root.resolve(), scopes=("project",), kind="project"),
                    ),
                )
            )
        },
    )
    install_root = tmp_path / "dispatch-install"
    install_root.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.delenv("AGENT_DISPATCH_REGISTRAR_DROPINS_DIR", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_DISCOVERY_CACHE_TTL_S", "60")

    calls = 0

    def fake_resolve() -> ActivationReport:
        nonlocal calls
        calls += 1
        return dual_activation

    monkeypatch.setattr(registrar_registry, "resolve_active_plugins", fake_resolve)

    # 1. Dual global + project roots pick the authoritative primary root without quarantine.
    first = scan_registrar_registry(previous={})
    second = scan_registrar_registry(previous=first.entries)
    assert calls == 1
    assert [d.declaration.name for d in first.declarations] == ["project-companion"]
    assert [d.declaration.name for d in second.declarations] == ["project-companion"]
    assert not any(f.reason == "duplicate" for f in first.findings)

    # 2. Indeterminate activation blocks unseen declarations while retaining prior ones.
    unseen_uncertain = scan_registrar_registry(
        previous={},
        activation_report=ActivationReport(
            authority=ScanAuthority.INDETERMINATE,
            decisions=dual_activation.decisions,
        ),
        include_plugins=True,
    )
    assert unseen_uncertain.declarations == ()

    uncertain = scan_registrar_registry(
        previous=first.entries,
        activation_report=ActivationReport(
            authority=ScanAuthority.INDETERMINATE, decisions={}
        ),
        include_plugins=True,
    )
    assert [d.declaration.name for d in uncertain.declarations] == ["project-companion"]
    assert any(f.status == "indeterminate" for f in uncertain.findings)
    registrar_registry.clear_registrar_discovery_cache()


def test_live_active_plugin_replaces_stale_legacy_registrar_dropin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registrar_registry.clear_registrar_discovery_cache()
    old_root = tmp_path / "old-agent-ssh"
    new_root = tmp_path / "new-agent-ssh"
    for r, decl_name in ((old_root, "stale-companion"), (new_root, "live-companion")):
        r.mkdir(parents=True)
        (r / "plugin.json").write_text(
            json.dumps({"name": "agent-ssh", "version": "1.2.3"}), encoding="utf-8"
        )
        d = r / "references" / "agent-dispatch" / "registrar"
        d.mkdir(parents=True)
        (d / "companion.json").write_text(json.dumps({"name": decl_name}), encoding="utf-8")

    source = "agent-ssh@copilot-extensions"
    install_root = tmp_path / "dispatch-install"
    dropins = install_root / "registrar.d"
    dropins.mkdir(parents=True)
    (dropins / "agent-ssh-copilot-extensions.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": source,
                "plugin_root": str(old_root.resolve()),
                "registrar": "references/agent-dispatch/registrar",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.delenv("AGENT_DISPATCH_REGISTRAR_DROPINS_DIR", raising=False)

    report = scan_registrar_registry(
        activation_report=_activation(new_root, source=source),
        include_plugins=True,
    )
    assert [d.declaration.name for d in report.declarations] == ["live-companion"]
    assert not any(f.reason == "duplicate" for f in report.findings)
    registrar_registry.clear_registrar_discovery_cache()


