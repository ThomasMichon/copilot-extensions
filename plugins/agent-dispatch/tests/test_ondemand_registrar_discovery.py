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
    assert report.findings == ()
    registrar_registry.clear_registrar_discovery_cache()


def test_stale_companion_dropin_superseded_and_reconciled_on_main_marketplace_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch.pool_source_snapshot import read_supervisor_declarations
    from agent_dispatch.registrar_discovery import RegistrarSources

    registrar_registry.clear_registrar_discovery_cache()
    legacy_root = tmp_path / "installed-plugins" / "copilot-extensions" / "agent-ssh"
    main_mp_root = tmp_path / "main-marketplace" / "plugins" / "agent-ssh"
    source = "agent-ssh@copilot-extensions"

    for root_dir, ver in ((legacy_root, "0.5.0"), (main_mp_root, "0.5.1")):
        root_dir.mkdir(parents=True)
        (root_dir / "plugin.json").write_text(
            json.dumps({"name": "agent-ssh", "version": ver}), encoding="utf-8",
        )
        scripts = root_dir / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "dtssh-companion.ps1").write_text("# stub\n", encoding="utf-8")
        (scripts / "companion-provider.py").write_text("# stub\n", encoding="utf-8")
        reg = root_dir / "references" / "agent-dispatch" / "registrar"
        reg.mkdir(parents=True)
        (reg / "ssh-companion.json").write_text(
            json.dumps({
                "name": "agent-ssh-companion",
                "owner": source,
                "kind": "plugin-companion",
                "spec": {
                    "command": ["scripts/dtssh-companion.ps1", "start"],
                    "stop_command": ["scripts/dtssh-companion.ps1", "stop"],
                    "config_provider": ["scripts/companion-provider.py"],
                    "health_probe": ["scripts/dtssh-companion.ps1", "health"],
                },
            }),
            encoding="utf-8",
        )

    install_root = tmp_path / "apps" / "agent-dispatch"
    dropins = install_root / "registrar.d"
    dropins.mkdir(parents=True)
    dropin_file = dropins / "agent-ssh-copilot-extensions.json"
    dropin_file.write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": source,
            "plugin_root": str(legacy_root.resolve()),
            "registrar": "references/agent-dispatch/registrar",
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.delenv("AGENT_DISPATCH_REGISTRAR_DROPINS_DIR", raising=False)
    live_activation = _activation(main_mp_root, source=source)
    monkeypatch.setattr(registrar_registry, "resolve_active_plugins", lambda: live_activation)

    # 1. Even before on-disk reconciliation, read_supervisor_declarations() sees complete=True
    #    and zero findings because live active-plugin discovery cleanly supersedes the single stale drop-in.
    read = read_supervisor_declarations(
        RegistrarSources(base=install_root / "registrar", activation_source=lambda: live_activation)
    )
    assert read.complete is True
    assert [d.name for d in read.declarations] == ["agent-ssh-companion"]

    # 2. Explicit include_plugins=False still flags identity-mismatch until reconciled on disk.
    strict_before = scan_registrar_registry(dropins, activation_report=live_activation, include_plugins=False)
    assert any(f.reason == "identity-mismatch" for f in strict_before.findings)

    # 3. reconcile_stale_dropins() atomically rewrites plugin_root on disk to the live authoritative root.
    reconciled = registrar_registry.reconcile_stale_dropins(activation_report=live_activation)
    assert len(reconciled) == 1
    assert reconciled[0]["plugin"] == source
    assert reconciled[0]["plugin_root"] == str(main_mp_root.resolve())
    updated_doc = json.loads(dropin_file.read_text(encoding="utf-8"))
    assert updated_doc["plugin_root"] == str(main_mp_root.resolve())
    assert updated_doc["registrar"] == "references/agent-dispatch/registrar"

    # 4. After reconciliation, even include_plugins=False (and registrar doctor) reports zero findings.
    strict_after = scan_registrar_registry(dropins, activation_report=live_activation, include_plugins=False)
    assert strict_after.findings == ()
    assert [d.declaration.name for d in strict_after.declarations] == ["agent-ssh-companion"]

    # 5. Duplicate stale drop-ins are NEVER silently suppressed or overwritten.
    dup_file = dropins / "agent-ssh-duplicate.json"
    for path in (dropin_file, dup_file):
        path.write_text(
            json.dumps({
                "schema_version": 1,
                "plugin": source,
                "plugin_root": str(legacy_root.resolve()),
                "registrar": "references/agent-dispatch/registrar",
            }),
            encoding="utf-8",
        )
    assert registrar_registry.reconcile_stale_dropins(activation_report=live_activation) == []
    dup_report = scan_registrar_registry(activation_report=live_activation, include_plugins=True)
    assert any(f.reason == "identity-mismatch" for f in dup_report.findings)
    registrar_registry.clear_registrar_discovery_cache()


def test_reconcile_skips_concurrently_modified_or_removed_dropins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registrar_registry.clear_registrar_discovery_cache()
    legacy_root = tmp_path / "legacy-ssh"
    live_root = tmp_path / "live-ssh"
    source = "agent-ssh@copilot-extensions"
    for r in (legacy_root, live_root):
        (r / "references" / "agent-dispatch" / "registrar").mkdir(parents=True)
        (r / "plugin.json").write_text(json.dumps({"name": "agent-ssh", "version": "1.0.0"}), encoding="utf-8")

    install_root = tmp_path / "apps" / "agent-dispatch"
    dropins = install_root / "registrar.d"
    dropins.mkdir(parents=True)
    dropin = dropins / "agent-ssh-copilot-extensions.json"
    stale_doc = {
        "schema_version": 1,
        "plugin": source,
        "plugin_root": str(legacy_root.resolve()),
        "registrar": "references/agent-dispatch/registrar",
    }
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    live_activation = _activation(live_root, source=source)

    # Case 1: Concurrent writer republishes a foreign dispatch_install_dir before commit -> skipped.
    dropin.write_text(json.dumps(stale_doc), encoding="utf-8")
    foreign_doc = {**stale_doc, "dispatch_install_dir": str(tmp_path / "other-dispatch")}

    def interleave_foreign(target: Path) -> None:
        target.write_text(json.dumps(foreign_doc), encoding="utf-8")

    res_foreign = registrar_registry.reconcile_stale_dropins(
        dropins, activation_report=live_activation, before_commit=interleave_foreign,
    )
    assert res_foreign == []
    assert json.loads(dropin.read_text(encoding="utf-8")) == foreign_doc

    # Case 2: Concurrent writer deletes drop-in before commit -> skipped, never recreated.
    dropin.write_text(json.dumps(stale_doc), encoding="utf-8")
    res_removed = registrar_registry.reconcile_stale_dropins(
        dropins, activation_report=live_activation, before_commit=lambda target: target.unlink(),
    )
    assert res_removed == []
    assert not dropin.exists()


def test_reconcile_skips_activation_when_empty_and_shares_activation_with_supervisor_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import source_start
    from agent_dispatch._registrar_plugin_cache import reconcile_stale_dropins_with_activation

    registrar_registry.clear_registrar_discovery_cache()
    install_root = tmp_path / "apps" / "agent-dispatch"
    install_root.mkdir(parents=True)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_root))
    monkeypatch.delenv("AGENT_DISPATCH_REGISTRAR_DROPINS_DIR", raising=False)

    calls = 0

    def counting_resolver() -> ActivationReport:
        nonlocal calls
        calls += 1
        return ActivationReport(authority=ScanAuthority.COMPLETE, decisions={})

    # 1. Absent registrar.d -> 0 activation calls.
    reconciled, shared = reconcile_stale_dropins_with_activation(activation_source=counting_resolver)
    assert reconciled == [] and shared is None and calls == 0

    # 2. Empty registrar.d -> 0 activation calls.
    dropins = install_root / "registrar.d"
    dropins.mkdir()
    reconciled, shared = reconcile_stale_dropins_with_activation(activation_source=counting_resolver)
    assert reconciled == [] and shared is None and calls == 0

    # 3. Single stale drop-in -> 1 activation call reused by supervisor_plan().
    legacy_root = tmp_path / "legacy-ssh"
    live_root = tmp_path / "live-ssh"
    source = "agent-ssh@copilot-extensions"
    for r in (legacy_root, live_root):
        (r / "references" / "agent-dispatch" / "registrar").mkdir(parents=True)
        (r / "plugin.json").write_text(json.dumps({"name": "agent-ssh", "version": "1.0.0"}), encoding="utf-8")
        (r / "references" / "agent-dispatch" / "registrar" / "lane.json").write_text(
            json.dumps({"name": "ssh-lane"}), encoding="utf-8",
        )
    (dropins / "agent-ssh-copilot-extensions.json").write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": source,
            "plugin_root": str(legacy_root.resolve()),
            "registrar": "references/agent-dispatch/registrar",
        }),
        encoding="utf-8",
    )
    live_activation = _activation(live_root, source=source)

    def counting_live_resolver() -> ActivationReport:
        nonlocal calls
        calls += 1
        return live_activation

    monkeypatch.setattr(registrar_registry, "resolve_active_plugins", counting_live_resolver)
    reconciled, shared = reconcile_stale_dropins_with_activation(activation_source=counting_live_resolver)
    assert len(reconciled) == 1 and shared is live_activation and calls == 1

    # Passing shared activation into supervisor_plan() performs 0 additional resolver calls.
    (install_root / "supervisor.env").write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    plan = source_start.supervisor_plan(install_root, activation_report=shared)
    assert plan is not None
    assert calls == 1
    registrar_registry.clear_registrar_discovery_cache()



