"""Advisory runtime-slot review, separate from the owner's GC transaction."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import runpy
from typing import Any, cast

from .footprint_migration_processes import _normalize
from .promoted_footprint import _ordinary
from .self_install import _runtime_scripts

_ReferenceReader = Callable[[Path], dict[str, list[str]]]


def reference_reader() -> _ReferenceReader | None:
    """Use Manager's bundled runtime reader, never code in an inspected slot."""
    path = _runtime_scripts() / "versioned_runtime_leases.py"
    try:
        _ordinary(path)
        return cast(_ReferenceReader, runpy.run_path(str(path))["read_runtime_references"])
    except (OSError, ValueError, RuntimeError, ImportError, SyntaxError, KeyError):
        return None


def slot_review(
    apps: list[dict[str, Any]], processes: dict[str, Any], *,
    new_footprint: bool, inventory_complete: bool, read_references: _ReferenceReader | None,
) -> dict[str, Any]:
    visible = {_normalize(ref["slot"]) for ref in processes.get("application_slot_references", ())}
    blockers = ["native-gc-custody-and-action-time-recheck-required"]
    if not new_footprint:
        blockers.append("application-footprint-not-confirmed")
    if not inventory_complete:
        blockers.append("application-inventory-incomplete")
    if processes.get("state") == "unknown" or processes.get("processes_missing_identity", 0):
        blockers.append("process-observation-incomplete")
    plan: list[dict[str, Any]] = []
    for app in apps:
        root = Path(app["root"])
        slots = [Path(slot) for slot in app["slots"]]
        if not slots and app["slots_complete"] and app["current"]["state"] == "absent":
            continue
        app_blockers = []
        if not app["slots_complete"]:
            app_blockers.append("slot-inventory-incomplete")
        current, rollback = app["current"], app["rollback"]
        observed_names = {_normalize(slot.name) for slot in slots}
        if current["state"] != "observed" or _normalize(current["value"]) not in observed_names:
            app_blockers.append("current-slot-unconfirmed")
        if (
            rollback["state"] == "unknown"
            or (rollback["state"] == "observed" and _normalize(rollback["value"]) not in observed_names)
        ):
            app_blockers.append("rollback-slot-unconfirmed")
        referenced: set[str] = set()
        if read_references is None:
            app_blockers.append("runtime-reference-reader-unavailable")
        else:
            try:
                _ordinary(root)
                reference_slots = read_references(root).values()
                referenced = {_normalize(name) for names in reference_slots for name in names}
            except (OSError, ValueError):
                app_blockers.append("runtime-reference-evidence-unavailable")
        rows = []
        for slot in slots:
            key = _normalize(slot.name)
            reasons = []
            if key == _normalize(current.get("value", "")):
                reasons.append("current-selector")
            if key == _normalize(rollback.get("value", "")):
                reasons.append("rollback-selector")
            if key in referenced:
                reasons.append("durable-runtime-reference")
            if _normalize(str(slot)) in visible:
                reasons.append("observed-process-reference")
            rows.append({
                "path": str(slot), "disposition": "retain" if reasons else "owner-review-required",
                "observed_protection": reasons,
            })
        plan.append({
            "application": app["application"], "root": str(root),
            "blockers": app_blockers, "slots": rows,
        })
    return {"state": "report-only", "blockers": blockers, "applications": plan}
