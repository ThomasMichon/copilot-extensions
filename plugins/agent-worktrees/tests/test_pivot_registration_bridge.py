"""Strict-typed regressions for unversioned pivot registration bridges and hashed-manifest retirement."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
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


def test_disabled_not_enabled_warning_is_debug_only_and_prunes_only_verified_hashed_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    from dropin_registry import WarningTracker

    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root, label="Canonical")
    disabled_activation = ActivationReport(ScanAuthority.COMPLETE, {})
    v3_pointer = json.dumps({
        "schema_version": 3, "plugin": source, "plugin_root": str(root.resolve()), "template": "sample.json",
    })

    # Hashed + valid canonical for disabled plugin -> only hashed is pruned, canonical stays not-enabled.
    both_dir = tmp_path / "both"
    both_dir.mkdir()
    hashed = both_dir / "sample.95a04d7c2907.json"
    canonical = both_dir / "sample.json"
    hashed.write_text(v3_pointer, encoding="utf-8")
    canonical.write_text(v3_pointer, encoding="utf-8")
    report = pivots.scan_pivot_registry(both_dir, materialize=False, activation_report=disabled_activation)
    reasons = {Path(f.entry).name: f.reason for f in report.findings}
    assert reasons == {"sample.95a04d7c2907.json": "identity-mismatch", "sample.json": "not-enabled"}

    pruned = pivots.prune_stale_entries(report, base=both_dir, apply=True)
    assert [Path(str(item["entry"])).name for item in pruned if item["removed"]] == ["sample.95a04d7c2907.json"]
    assert not hashed.exists()
    assert canonical.exists()

    # Remaining canonical not-enabled finding stays in doctor report, logs only at DEBUG, never WARNING.
    after = pivots.scan_pivot_registry(both_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in after.findings] == ["not-enabled"]
    monkeypatch.setattr(
        pivots, "_WARNING_TRACKER", WarningTracker(limit=10, repeat_after_seconds=3600),
    )
    with caplog.at_level(logging.DEBUG, logger="agent-worktrees"):
        pivots.warn_pivot_findings(after)
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any(rec.levelno == logging.DEBUG and "reason=not-enabled" in rec.message for rec in caplog.records)
    assert any(isinstance(h, logging.NullHandler) for h in pivots.log.handlers)

    # Sole hashed manifest without canonical replacement is NOT auto-pruned.
    alone_dir = tmp_path / "alone"
    alone_dir.mkdir()
    sole = alone_dir / "sample.95a04d7c2907.json"
    sole.write_text(v3_pointer, encoding="utf-8")
    alone_report = pivots.scan_pivot_registry(alone_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in alone_report.findings] == ["not-enabled"]
    assert pivots.prune_stale_entries(alone_report, base=alone_dir, apply=True) == []
    assert sole.exists()

    # Relative plugin_root or non-scalar schema_version in canonical does not crash or prune the hashed entry.
    for case, canonical_doc in (
        ("relative-root", {"schema_version": 3, "plugin": source, "plugin_root": "relative/plugin", "template": "sample.json"}),
        ("list-schema", {"schema_version": [3], "plugin": source, "plugin_root": str(root.resolve()), "template": "sample.json"}),
    ):
        case_dir = tmp_path / case
        case_dir.mkdir()
        case_hashed = case_dir / "sample.95a04d7c2907.json"
        case_hashed.write_text(v3_pointer, encoding="utf-8")
        (case_dir / "sample.json").write_text(json.dumps(canonical_doc), encoding="utf-8")
        case_report = pivots.scan_pivot_registry(case_dir, materialize=False, activation_report=disabled_activation)
        assert {Path(f.entry).name: f.reason for f in case_report.findings}["sample.95a04d7c2907.json"] == "not-enabled"
        pruned_case = pivots.prune_stale_entries(case_report, base=case_dir, apply=True)
        assert not any(Path(str(item["entry"])).name == "sample.95a04d7c2907.json" and item["removed"] for item in pruned_case)
        assert case_hashed.exists()

    # Case-only self-match and NUL in template never abort scan or prune the sole registration.
    case_only_dir = tmp_path / "case-only"
    case_only_dir.mkdir()
    sole_upper = case_only_dir / "Sample.json"
    sole_upper.write_text(v3_pointer, encoding="utf-8")
    case_only_report = pivots.scan_pivot_registry(case_only_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in case_only_report.findings] == ["not-enabled"]
    assert pivots.prune_stale_entries(case_only_report, base=case_only_dir, apply=True) == []
    assert sole_upper.exists()

    nul_dir = tmp_path / "nul-template"
    nul_dir.mkdir()
    nul_entry = nul_dir / "sample.95a04d7c2907.json"
    nul_entry.write_text(
        json.dumps({"schema_version": 3, "plugin": source, "plugin_root": str(root.resolve()), "template": "bad\x00.json"}),
        encoding="utf-8",
    )
    nul_report = pivots.scan_pivot_registry(nul_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in nul_report.findings] == ["not-enabled"]
    assert pivots.prune_stale_entries(nul_report, base=nul_dir, apply=True) == []
    assert nul_entry.exists()
