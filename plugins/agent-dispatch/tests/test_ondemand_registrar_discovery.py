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

    # 3. Editing a declaration file invalidates the cache immediately.
    decl_path.write_text(json.dumps({"name": "ssh-companion-v2"}), encoding="utf-8")
    st = decl_path.stat()
    os.utime(decl_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    fourth = scan_registrar_registry()
    assert calls == 3
    assert [d.declaration.name for d in fourth.declarations] == ["ssh-companion-v2"]
    registrar_registry.clear_registrar_discovery_cache()
