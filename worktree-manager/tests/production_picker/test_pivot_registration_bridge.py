"""Strict-typed regressions for unversioned pivot bridges, hashed-manifest retirement, and combined Tasks steer."""

from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
from typing import Any

import pytest
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from worktree_manager.form_requests import prepared_record, request_contract, resolve_request
from worktree_manager.production_picker.picker_tui import (
    engine_form_requests as requests,
    pivot_registry_scan,
    pivots,
)
from worktree_manager.production_picker.picker_tui.task_category_filter import (
    combine_task_categories,
)

REPO = Path(__file__).resolve().parents[3]
DISPATCH_PIVOT = REPO / "plugins" / "agent-dispatch" / "pivots" / "agent-dispatch.json"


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


def _prior_dispatch_tasks() -> dict[str, Any]:
    prior: dict[str, Any] = json.loads(DISPATCH_PIVOT.read_text(encoding="utf-8"))
    prior.pop("view_actions", None)
    prior["list"] = prior["list"][:-2]
    prior["actions"] = [a for a in prior["actions"] if a.get("key") != "inspect-evidence"]
    steer = next(a for a in prior["actions"] if a.get("key") == "steer")
    steer.pop("result_view", None)
    steer.pop("draft", None)
    steer.pop("request", None)
    steer["run"] = [
        "agent-dispatch", "steer", "submit", "{task_id}", "{fields}", "--expected-status", "{status}",
    ]
    return prior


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

    # Root/version move resolves dynamically without rewriting or downgrading the bridge.
    second = pivots.scan_pivot_registry(registry, activation_report=_active_report(source, new_root))
    assert [p.label for p in second.pivots] == ["V2"]
    assert not second.findings
    assert bridge.read_text(encoding="utf-8") == bridge_text


def test_tampered_unversioned_bridge_is_rejected_as_invalid_entry(tmp_path: Path) -> None:
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root)
    registry = tmp_path / "pivots"
    registry.mkdir()
    bridge = registry / "sample.json"
    bridge.write_text(
        json.dumps({"plugin": source, "template": "sample.json", "list": ["untrusted"]}),
        encoding="utf-8",
    )

    report = pivots.scan_pivot_registry(
        registry, materialize=False, activation_report=_active_report(source, root)
    )
    assert report.active_entries == {}
    assert report.findings[0].reason == "invalid-entry"


def test_hashed_legacy_manifest_is_inactive_and_never_shadows_canonical(tmp_path: Path) -> None:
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


def test_non_hash_alias_pointer_is_inactive_and_never_shadows_canonical(tmp_path: Path) -> None:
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


def test_canonical_legacy_v2_entry_has_unknown_legacy_precedence(tmp_path: Path) -> None:
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    command = _command(root)
    _template(root, label="Live")
    registry = tmp_path / "pivots"
    registry.mkdir()
    legacy = registry / "sample.json"
    legacy.write_text(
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

    report = pivots.scan_pivot_registry(
        registry, materialize=False, activation_report=_active_report(source, root)
    )
    assert len(report.contributions) == 1
    assert report.contributions[0].entry_class == "unknown-legacy"


@pytest.mark.parametrize("mutation", ["remove-abandon", "flip-confirm"])
def test_operator_customized_legacy_v1_tasks_actions_are_preserved(
    tmp_path: Path, mutation: str
) -> None:
    source = "agent-dispatch@copilot-extensions"
    root = tmp_path / "agent-dispatch"
    (root / "pivots").mkdir(parents=True)
    for name in ("agent-dispatch", "agent-dispatch-board", "agent-bridge"):
        _command(root, name)
    (root / "pivots" / "agent-dispatch.json").write_text(
        DISPATCH_PIVOT.read_text(encoding="utf-8"), encoding="utf-8"
    )
    customized = _prior_dispatch_tasks()
    if mutation == "remove-abandon":
        customized["actions"] = [a for a in customized["actions"] if a.get("key") != "abandon"]
    else:
        abandon = next(a for a in customized["actions"] if a.get("key") == "abandon")
        abandon["confirm"] = not bool(abandon.get("confirm", False))

    registry = tmp_path / "pivots"
    registry.mkdir()
    entry = registry / "agent-dispatch.json"
    before = json.dumps(customized, indent=2) + "\n"
    entry.write_text(before, encoding="utf-8")

    pivots.scan_pivot_registry(registry, activation_report=_active_report(source, root))
    assert entry.read_text(encoding="utf-8") == before


def test_combined_dispatch_tasks_pivot_matches_current_request_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "agent-dispatch@copilot-extensions"
    root = tmp_path / "agent-dispatch"
    registry = tmp_path / "pivots"
    _command(root, "agent-dispatch")
    _command(root, "agent-dispatch-board")
    (root / "pivots").mkdir(parents=True)
    spec = {
        "prepare": ["agent-dispatch", "prepare", "{task_id}", "{request_id}", "{json.owner_scope}", "{fields}"],
        "receipt": ["agent-dispatch", "receipt", "{json.prepared_request}"],
        "scope_from": "owner_scope",
        "prepared_scope_from": "scope",
        "identity_from": "id",
    }
    for filename, category, label in (
        ("agent-dispatch.json", "work", "Tasks"),
        ("agent-dispatch-maintenance.json", "maintenance", "Maintenance tasks"),
    ):
        raw = {
            "schema_version": 1,
            "label": label,
            "list": ["agent-dispatch-board", "--machine", "{machine}", "--category", category],
            "actions": [
                {
                    "key": "steer",
                    "label": "Steer",
                    "kind": "form",
                    "fields_from": "card.fields",
                    "request": deepcopy(spec),
                    "run": ["agent-dispatch", "submit", "{json.prepared_request}"],
                }
            ],
        }
        (root / "pivots" / filename).write_text(json.dumps(raw), encoding="utf-8")

    activation = _active_report(source, root)
    monkeypatch.setenv("AGENT_WORKTREES_PIVOTS_DIR", str(registry))
    monkeypatch.setattr(pivot_registry_scan, "resolve_active_plugins", lambda: activation)

    report = pivots.scan_pivot_registry(registry, activation_report=activation)
    combined = combine_task_categories([  # type: ignore[no-untyped-call]
        {"label": p.label, "kind": "registered", "pivot": p}
        for p in report.pivots
    ])
    assert len(combined) == 1
    reg = combined[0]["pivot"]
    assert "--limit-per-category" in reg.list_cmd
    action = next(a for a in reg.actions if a.key == "steer")
    contract = request_contract(reg, action)
    matched_reg, matched_action = requests.current_request_action(contract)
    assert matched_reg == reg and matched_action == action

    ctx = {
        "request_id": "req-1",
        "task_id": "task-1",
        "machine": "host-1",
        "owner_scope": {"installation": "inst-1", "queue": "q-1", "machine": "host-1"},
    }
    record = prepared_record(
        reg,
        action,
        ctx,
        {"comments": "Hold"},
        {"card": "draft"},
        {"id": "req-1", "scope": ctx["owner_scope"]},
    )
    assert resolve_request(record, requests.current_request_registrations())[0] == reg

    # Fail-closed once provider is disabled.
    monkeypatch.setattr(
        pivot_registry_scan,
        "resolve_active_plugins",
        lambda: ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    with pytest.raises(ValueError, match="unavailable or changed"):
        requests.current_request_action(contract)


def test_disabled_not_enabled_warning_is_debug_only_and_keeps_doctor_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    from dropin_registry import WarningTracker

    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root, label="Canonical")
    registry = tmp_path / "pivots"
    pivots.scan_pivot_registry(registry, activation_report=_active_report(source, root))
    disabled = pivots.scan_pivot_registry(
        registry,
        materialize=False,
        activation_report=ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    assert len(disabled.findings) == 1
    assert disabled.findings[0].reason == "not-enabled"

    monkeypatch.setattr(
        pivot_registry_scan, "_WARNING_TRACKER", WarningTracker(limit=10, repeat_after_seconds=3600),
    )
    with caplog.at_level(logging.DEBUG, logger="agent-worktrees"):
        pivots.warn_pivot_findings(disabled)
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any(rec.levelno == logging.DEBUG and "reason=not-enabled" in rec.message for rec in caplog.records)
    assert any(isinstance(h, logging.NullHandler) for h in pivot_registry_scan.log.handlers)


def test_disabled_hashed_duplicate_requires_valid_canonical_replacement(tmp_path: Path) -> None:
    source = "sample@example-marketplace"
    root = tmp_path / "plugin"
    _command(root)
    _template(root, label="Canonical")
    disabled_activation = ActivationReport(ScanAuthority.COMPLETE, {})

    # 1. Both hashed + valid canonical exist: hashed becomes prunable identity-mismatch, canonical stays not-enabled.
    both_dir = tmp_path / "both"
    both_dir.mkdir()
    hashed = both_dir / "sample.95a04d7c2907.json"
    canonical = both_dir / "sample.json"
    v3_pointer = json.dumps({
        "schema_version": 3, "plugin": source, "plugin_root": str(root.resolve()), "template": "sample.json",
    })
    hashed.write_text(v3_pointer, encoding="utf-8")
    canonical.write_text(v3_pointer, encoding="utf-8")
    both_report = pivots.scan_pivot_registry(both_dir, materialize=False, activation_report=disabled_activation)
    reasons_both = {Path(f.entry).name: f.reason for f in both_report.findings}
    assert reasons_both == {"sample.95a04d7c2907.json": "identity-mismatch", "sample.json": "not-enabled"}

    # 2. Hashed file alone (no canonical): stays not-enabled so auto-prune never deletes sole registration.
    alone_dir = tmp_path / "alone"
    alone_dir.mkdir()
    (alone_dir / "sample.95a04d7c2907.json").write_text(v3_pointer, encoding="utf-8")
    alone_report = pivots.scan_pivot_registry(alone_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in alone_report.findings] == ["not-enabled"]

    # 3. Canonical belongs to a foreign plugin: hashed stays not-enabled.
    foreign_dir = tmp_path / "foreign"
    foreign_dir.mkdir()
    (foreign_dir / "sample.95a04d7c2907.json").write_text(v3_pointer, encoding="utf-8")
    (foreign_dir / "sample.json").write_text(
        json.dumps({"plugin": "other@example-marketplace", "template": "sample.json"}),
        encoding="utf-8",
    )
    foreign_report = pivots.scan_pivot_registry(foreign_dir, materialize=False, activation_report=disabled_activation)
    reasons_foreign = {Path(f.entry).name: f.reason for f in foreign_report.findings}
    assert reasons_foreign["sample.95a04d7c2907.json"] == "not-enabled"

    # 4. Canonical has relative plugin_root or non-scalar schema_version: scan succeeds and hashed stays not-enabled.
    bad_root_dir = tmp_path / "bad-root"
    bad_root_dir.mkdir()
    (bad_root_dir / "sample.95a04d7c2907.json").write_text(v3_pointer, encoding="utf-8")
    (bad_root_dir / "sample.json").write_text(
        json.dumps({"schema_version": 3, "plugin": source, "plugin_root": "relative/plugin", "template": "sample.json"}),
        encoding="utf-8",
    )
    bad_root_report = pivots.scan_pivot_registry(bad_root_dir, materialize=False, activation_report=disabled_activation)
    assert {Path(f.entry).name: f.reason for f in bad_root_report.findings}["sample.95a04d7c2907.json"] == "not-enabled"

    bad_schema_dir = tmp_path / "bad-schema"
    bad_schema_dir.mkdir()
    (bad_schema_dir / "sample.95a04d7c2907.json").write_text(v3_pointer, encoding="utf-8")
    (bad_schema_dir / "sample.json").write_text(
        json.dumps({"schema_version": [3], "plugin": source, "plugin_root": str(root.resolve()), "template": "sample.json"}),
        encoding="utf-8",
    )
    bad_schema_report = pivots.scan_pivot_registry(bad_schema_dir, materialize=False, activation_report=disabled_activation)
    assert {Path(f.entry).name: f.reason for f in bad_schema_report.findings}["sample.95a04d7c2907.json"] == "not-enabled"

    # 5. Case-only self-match (on case-insensitive filesystems) and NUL in template never prune or abort scan.
    case_only_dir = tmp_path / "case-only"
    case_only_dir.mkdir()
    (case_only_dir / "Sample.json").write_text(v3_pointer, encoding="utf-8")
    case_only_report = pivots.scan_pivot_registry(case_only_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in case_only_report.findings] == ["not-enabled"]

    nul_dir = tmp_path / "nul-template"
    nul_dir.mkdir()
    (nul_dir / "sample.95a04d7c2907.json").write_text(
        json.dumps({"schema_version": 3, "plugin": source, "plugin_root": str(root.resolve()), "template": "bad\x00.json"}),
        encoding="utf-8",
    )
    nul_report = pivots.scan_pivot_registry(nul_dir, materialize=False, activation_report=disabled_activation)
    assert [f.reason for f in nul_report.findings] == ["not-enabled"]
