"""Selection markers and dual-layout + legacy ``versioned_runtime`` slot receipts."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._dual_layout_fs import check_ordinary_path, is_link_or_reparse_point, write_atomic
from ._dual_layout_runtime import (
    SELECTION_MARKER,
    legacy_slot_python as _legacy_slot_python,
    validate_slot_id as _validate_slot_id,
)

COMPLETE_MARKER = ".install-complete.json"
CURRENT_MARKER = "current-version"
ROLLBACK_MARKER = "last-known-good"
SLOT_RECEIPT_SCHEMA = "copilot-extensions.dual-layout-slot"


@dataclass(frozen=True)
class SelectionState:
    """Atomic active + rollback slot selection state for a runtime root."""

    current_slot: str | None
    rollback_slot: str | None


def _read_legacy_marker(runtime_root: Path, marker_name: str) -> str | None:
    marker = runtime_root / marker_name
    if not marker.exists() and not is_link_or_reparse_point(marker):
        return None
    check_ordinary_path(marker, root=runtime_root)
    if not marker.is_file():
        return None
    value = marker.read_text(encoding="utf-8").strip()
    return _validate_slot_id(value) if value else None


def read_selection(runtime_root: Path) -> SelectionState:
    """Read the authoritative single-file selection (falling back to legacy markers)."""
    check_ordinary_path(runtime_root)
    selection_file = runtime_root / SELECTION_MARKER
    if selection_file.exists() or is_link_or_reparse_point(selection_file):
        check_ordinary_path(selection_file, root=runtime_root)
        if not selection_file.is_file():
            raise ValueError(f"Selection marker is not an ordinary file: {selection_file}")
        current: str | None = None
        rollback: str | None = None
        for line in selection_file.read_text(encoding="utf-8").splitlines():
            key, sep, raw = line.partition("=")
            if not sep:
                continue
            value = raw.strip()
            if key == "CURRENT_SLOT" and value:
                current = _validate_slot_id(value)
            elif key == "ROLLBACK_SLOT" and value:
                rollback = _validate_slot_id(value)
        return SelectionState(current_slot=current, rollback_slot=rollback)
    return SelectionState(
        current_slot=_read_legacy_marker(runtime_root, CURRENT_MARKER),
        rollback_slot=_read_legacy_marker(runtime_root, ROLLBACK_MARKER),
    )


def commit_selection(runtime_root: Path, current_slot: str, rollback_slot: str | None) -> None:
    """Atomically publish active + rollback slots in ONE temp+fsync+replace file."""
    _validate_slot_id(current_slot)
    lines = [f"CURRENT_SLOT={current_slot}"]
    if rollback_slot is not None:
        _validate_slot_id(rollback_slot)
        lines.append(f"ROLLBACK_SLOT={rollback_slot}")
    else:
        lines.append("ROLLBACK_SLOT=")
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    write_atomic(runtime_root / SELECTION_MARKER, payload)


def validate_legacy_receipt(data: object, slot_id: str) -> dict[str, Any] | None:
    """Validate a legacy ``versioned_runtime.mark_complete()`` completion receipt."""
    if not isinstance(data, dict):
        return None
    allowed = {"version", "completed_at", "pid", "payload_hash"}
    required = {"version", "completed_at", "pid"}
    if not required.issubset(data) or not set(data).issubset(allowed):
        return None
    if not isinstance(data["version"], str) or data["version"] != slot_id:
        return None
    if not isinstance(data["completed_at"], str) or not data["completed_at"].strip():
        return None
    pid = data["pid"]
    if not isinstance(pid, int) or isinstance(pid, bool) or pid < 0:
        return None
    if "payload_hash" in data and not isinstance(data["payload_hash"], str):
        return None
    return data


def is_legacy_receipt(receipt: dict[str, Any]) -> bool:
    return receipt.get("schema") != SLOT_RECEIPT_SCHEMA


def read_slot_receipt(slot: Path) -> dict[str, Any] | None:
    """Return the parsed dual-layout or legacy ``versioned_runtime`` receipt, or ``None``."""
    if is_link_or_reparse_point(slot) or not slot.is_dir():
        return None
    marker = slot / COMPLETE_MARKER
    if not marker.exists() and not is_link_or_reparse_point(marker):
        return None
    check_ordinary_path(marker, root=slot)
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") == SLOT_RECEIPT_SCHEMA:
        return data
    return validate_legacy_receipt(data, slot.name)


def _slot_runtime_paths(slot: Path, receipt: dict[str, Any]) -> tuple[Path, Path, Path] | None:
    py_rel = receipt.get("python_relpath")
    ep_rel = receipt.get("entrypoint_relpath")
    run_rel = receipt.get("runner_relpath")
    if not (isinstance(py_rel, str) and isinstance(ep_rel, str) and isinstance(run_rel, str)):
        return None
    if not (py_rel and ep_rel and run_rel):
        return None
    py_path = slot / py_rel
    ep_path = slot / ep_rel
    run_path = slot / run_rel
    for item in (py_path, ep_path, run_path):
        check_ordinary_path(item, root=slot)
        if not item.is_file():
            return None
    return py_path, ep_path, run_path


def slot_is_complete(runtime_root: Path, slot_id: str) -> bool:
    """True when ``runtime_root/versions/<slot_id>`` carries a valid dual-layout or legacy receipt."""
    _validate_slot_id(slot_id)
    slot = runtime_root / "versions" / slot_id
    if is_link_or_reparse_point(slot) or not slot.is_dir():
        return False
    check_ordinary_path(slot, root=runtime_root)
    receipt = read_slot_receipt(slot)
    if receipt is None:
        return False
    if is_legacy_receipt(receipt):
        return receipt.get("version") == slot_id and _legacy_slot_python(slot) is not None
    if receipt.get("slot_id") != slot_id:
        return False
    if not (slot / "pyproject.toml").is_file() or is_link_or_reparse_point(slot / "pyproject.toml"):
        return False
    try:
        return _slot_runtime_paths(slot, receipt) is not None
    except ValueError:
        return False


def slot_matches_source(runtime_root: Path, slot_id: str, source: Any) -> bool:
    """True only when ``slot_id`` is complete AND matches the exact admitted source identity."""
    if not slot_is_complete(runtime_root, slot_id):
        return False
    receipt = read_slot_receipt(runtime_root / "versions" / slot_id)
    if receipt is None or is_legacy_receipt(receipt):
        return False
    return (
        receipt.get("slot_id") == slot_id
        and receipt.get("domain") == source.domain
        and receipt.get("layout") == source.layout
        and receipt.get("package_name") == source.package_name
        and receipt.get("runtime_version") == source.version
        and receipt.get("source_digest") == source.source_digest
    )
