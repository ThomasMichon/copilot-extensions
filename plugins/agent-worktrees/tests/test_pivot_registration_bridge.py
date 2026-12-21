"""Strict-typed regressions for unversioned pivot registration bridges and hashed-manifest retirement."""

from __future__ import annotations

import json
import os
from pathlib import Path

from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from agent_worktrees.picker_support import pivot_registry_scan as pivots


def _command(root: Path, name: str = "sample") -> Path:
    suffix = ".cmd" if os.name == "nt" else ""
    command = root / "bin" / f"{name}{suffix}"
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_text("@exit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        command.chmod(0o755)
    return command


def _template(
    root: Path,
    *,
    filename: str = "sample.json",
    label: str = "Sample",
    command: str = "sample",
) -> Path:
    path = root / "pivots" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "label": label, "list": [command, "list"]}),
        encoding="utf-8",
    )
    return path


def _active_report(source: str, root: Path) -> ActivationReport:
    plugin_name, marketplace = source.split("@", 1)
    active = ActivePlugin(
        source=source,
        name=plugin_name,
        marketplace=marketplace,
        root=root.resolve(),
        scopes=("global",),
    )
    return ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={source: EntryDecision.active(active)},
    )


def test_unversioned_bridge_resolves_across_root_moves_and_is_preserved(tmp_path: Path) -> None:
    source = "sample@example-marketplace"
    old_root = tmp_path / "plugin-v1"
    new_root = tmp_path / "plugin-v2"
    _command(old_root)
    _template(old_root, label="V1")
    _command(new_root)
    _template(new_root, label="V2")
    registry = tmp_path / "pivots"
    registry.mkdir()
    bridge = registry / "sample.json"
    bridge_text = json.dumps({"plugin": source, "template": "sample.json"}, indent=2, sort_keys=True) + "\n"
    bridge.write_text(bridge_text, encoding="utf-8")

    first = pivots.scan_pivot_registry(registry, activation_report=_active_report(source, old_root))
    assert [p.label for p in first.pivots] == ["V1"]
    assert first.contributions[0].entry_class == "managed-plugin"
    assert not first.findings
    assert bridge.read_text(encoding="utf-8") == bridge_text

    second = pivots.scan_pivot_registry(registry, activation_report=_active_report(source, new_root))
    assert [p.label for p in second.pivots] == ["V2"]
    assert not second.findings
    assert bridge.read_text(encoding="utf-8") == bridge_text


def test_hashed_legacy_manifest_is_inactive_prunable_and_never_shadows_canonical(tmp_path: Path) -> None:
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    command = _command(root)
    _template(root, label="Canonical")
    registry = tmp_path / "pivots"
    registry.mkdir()
    hashed = registry / "sample.95a04d7c2907.json"
    hashed.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
                "label": "StaleHashed",
                "list": [str(command.resolve()), "list"],
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(registry, activation_report=_active_report(source, root))
    assert [p.label for p in report.pivots] == ["Canonical"]
    assert [c.entry.name for c in report.contributions] == ["sample.json"]
    assert any(
        f.entry == str(hashed) and f.status == "inactive" and f.reason == "identity-mismatch"
        for f in report.findings
    )

    pruned = pivots.prune_stale_entries(report, base=registry, apply=True)
    assert any(item["entry"] == str(hashed) and item["removed"] is True for item in pruned)
    assert not hashed.exists()
    assert (registry / "sample.json").exists()


def test_non_hash_alias_pointer_is_inactive_prunable_and_never_shadows_canonical(
    tmp_path: Path,
) -> None:
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root, label="Canonical")
    registry = tmp_path / "pivots"
    registry.mkdir()
    alias = registry / "aaa.json"
    alias.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
            }
        ),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(registry, activation_report=_active_report(source, root))
    assert [p.label for p in report.pivots] == ["Canonical"]
    assert [c.entry.name for c in report.contributions] == ["sample.json"]
    assert any(
        f.entry == str(alias) and f.status == "inactive" and f.reason == "identity-mismatch"
        for f in report.findings
    )

    pruned = pivots.prune_stale_entries(report, base=registry, apply=True)
    assert any(item["entry"] == str(alias) and item["removed"] is True for item in pruned)
    assert not alias.exists()
    assert (registry / "sample.json").exists()


def test_tampered_bridge_rejected_and_v2_precedence_is_unknown_legacy(tmp_path: Path) -> None:
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    command = _command(root)
    _template(root, label="Live")
    registry = tmp_path / "pivots"
    registry.mkdir()
    entry = registry / "sample.json"
    entry.write_text(
        json.dumps({"plugin": source, "template": "sample.json", "plugin_root": str(root)}),
        encoding="utf-8",
    )

    tampered = pivots.scan_pivot_registry(
        registry, materialize=False, activation_report=_active_report(source, root)
    )
    assert tampered.active_entries == {}
    assert tampered.findings[0].reason == "invalid-entry"

    entry.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "plugin": source,
                "plugin_root": str(root.resolve()),
                "template": "sample.json",
                "label": "Legacy",
                "list": [str(command.resolve()), "list"],
            }
        ),
        encoding="utf-8",
    )
    legacy = pivots.scan_pivot_registry(
        registry, materialize=False, activation_report=_active_report(source, root)
    )
    assert len(legacy.contributions) == 1
    assert legacy.contributions[0].entry_class == "unknown-legacy"
