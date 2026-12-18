"""Selection markers and dual-layout + legacy ``versioned_runtime`` slot receipts."""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._dual_layout_fs import (
    COMPLETE_MARKER as COMPLETE_MARKER,
    check_ordinary_path,
    is_link_or_reparse_point,
    write_atomic,
)
from ._dual_layout_runtime import (
    SELECTION_MARKER,
    legacy_slot_python as _legacy_slot_python,
    validate_slot_id as _validate_slot_id,
)

CURRENT_MARKER = "current-version"
ROLLBACK_MARKER = "last-known-good"
SLOT_RECEIPT_SCHEMA = "copilot-extensions.dual-layout-slot"
_SLOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


@dataclass(frozen=True)
class SelectionState:
    """Atomic active + rollback slot selection state for a runtime root."""

    current_slot: str | None
    rollback_slot: str | None


def _read_legacy_marker(
    runtime_root: Path, marker_name: str, *, allow_malformed: bool = False,
) -> str | None:
    marker = runtime_root / marker_name
    if not marker.exists() and not is_link_or_reparse_point(marker):
        return None
    check_ordinary_path(marker, root=runtime_root)
    if not marker.is_file():
        raise ValueError(f"Legacy marker is not an ordinary file: {marker}")
    try:
        value = marker.read_text(encoding="utf-8").strip()
        return _validate_slot_id(value) if value else None
    except (UnicodeError, ValueError):
        if allow_malformed:
            return None
        raise


def _parse_selection_text(text: str, marker: Path) -> SelectionState:
    current: str | None = None
    rollback: str | None = None
    seen_current = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, sep, raw = line.partition("=")
        if not sep or key not in {"CURRENT_SLOT", "ROLLBACK_SLOT"}:
            raise ValueError(f"Malformed selection marker line in {marker}: {raw_line!r}")
        value = raw.strip()
        if key == "CURRENT_SLOT":
            if not value:
                raise ValueError(f"Empty CURRENT_SLOT in selection marker: {marker}")
            current = _validate_slot_id(value)
            seen_current = True
        elif key == "ROLLBACK_SLOT" and value:
            rollback = _validate_slot_id(value)
    if not seen_current:
        raise ValueError(f"Selection marker missing CURRENT_SLOT: {marker}")
    return SelectionState(current_slot=current, rollback_slot=rollback)


def read_selection(runtime_root: Path, *, allow_malformed: bool = False) -> SelectionState:
    """Read the authoritative single-file selection (falling back to legacy markers)."""
    check_ordinary_path(runtime_root)
    selection_file = runtime_root / SELECTION_MARKER
    if selection_file.exists() or is_link_or_reparse_point(selection_file):
        check_ordinary_path(selection_file, root=runtime_root)
        if not selection_file.is_file():
            raise ValueError(f"Selection marker is not an ordinary file: {selection_file}")
        try:
            text = selection_file.read_text(encoding="utf-8")
            return _parse_selection_text(text, selection_file)
        except (UnicodeError, ValueError):
            if allow_malformed:
                return SelectionState(current_slot=None, rollback_slot=None)
            raise
    return SelectionState(
        current_slot=_read_legacy_marker(runtime_root, CURRENT_MARKER, allow_malformed=allow_malformed),
        rollback_slot=_read_legacy_marker(runtime_root, ROLLBACK_MARKER, allow_malformed=allow_malformed),
    )


def read_incumbent_selection(runtime_root: Path) -> SelectionState:
    """Read incumbent selection for reuse/rollback while treating corrupt content as unavailable.

    Path-safety checks (links, reparse points, non-ordinary files) still fail closed.
    """
    return read_selection(runtime_root, allow_malformed=True)


def commit_selection(runtime_root: Path, current_slot: str, rollback_slot: str | None) -> None:
    """Atomically publish active + rollback slots and synchronize legacy selection markers."""
    _validate_slot_id(current_slot)
    if rollback_slot is not None:
        _validate_slot_id(rollback_slot)
    selection_path = runtime_root / SELECTION_MARKER
    current_path = runtime_root / CURRENT_MARKER
    rollback_path = runtime_root / ROLLBACK_MARKER
    for marker_path in (selection_path, current_path, rollback_path):
        check_ordinary_path(marker_path, root=runtime_root)
        if marker_path.exists() and not marker_path.is_file():
            raise ValueError(f"Selection marker target is not an ordinary file: {marker_path}")
    lines = [
        f"CURRENT_SLOT={current_slot}",
        f"ROLLBACK_SLOT={rollback_slot or ''}",
    ]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    write_atomic(selection_path, payload)
    write_atomic(current_path, (current_slot + "\n").encode("utf-8"))
    if rollback_slot is not None:
        write_atomic(rollback_path, (rollback_slot + "\n").encode("utf-8"))
    elif rollback_path.exists() and not is_link_or_reparse_point(rollback_path):
        rollback_path.unlink(missing_ok=True)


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


def find_reusable_slot(
    runtime_root: Path, base_slot_id: str, source: Any,
) -> str | None:
    """Find an existing complete slot matching ``source`` (preferring the active generation)."""
    selection = read_incumbent_selection(runtime_root)
    candidates: list[str] = []
    if selection.current_slot is not None and (
        selection.current_slot == base_slot_id
        or selection.current_slot.startswith(f"{base_slot_id}-g")
    ):
        candidates.append(selection.current_slot)
    if base_slot_id not in candidates:
        candidates.append(base_slot_id)
    versions_dir = runtime_root / "versions"
    if versions_dir.is_dir() and not is_link_or_reparse_point(versions_dir):
        for entry in sorted(versions_dir.iterdir()):
            if (
                entry.name.startswith(f"{base_slot_id}-g")
                and entry.name not in candidates
                and _SLOT_ID_RE.fullmatch(entry.name)
            ):
                candidates.append(entry.name)
    for cand in candidates:
        if slot_matches_source(runtime_root, cand, source):
            return cand
    return None


def allocate_fresh_slot_id(versions_dir: Path, base_slot_id: str) -> str:
    """Allocate a fresh non-colliding slot ID without ever displacing an existing slot directory."""
    base_path = versions_dir / base_slot_id
    if not base_path.exists() and not is_link_or_reparse_point(base_path):
        return base_slot_id
    while True:
        candidate = _validate_slot_id(f"{base_slot_id}-g{uuid.uuid4().hex[:8]}")
        cand_path = versions_dir / candidate
        if not cand_path.exists() and not is_link_or_reparse_point(cand_path):
            return candidate


def select_next_rollback(
    runtime_root: Path, selection: SelectionState, next_slot_id: str,
) -> str | None:
    """Capture the incumbent slot as rollback anchor when complete (dual-layout or legacy)."""
    previous = selection.current_slot
    if previous is not None and previous != next_slot_id and slot_is_complete(runtime_root, previous):
        return previous
    return selection.rollback_slot
