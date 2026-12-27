"""Settle only uncertain reconciliation whose before/after state can be read back."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from . import footprint_convergence as convergence
from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_state as states
from . import footprint_reconciliation_records as records

_RECEIPT_SCHEMA = "copilot-extensions.footprint-reconciliation"


def _hold_bytes(receipt: Path) -> bytes:
    return hashlib.sha256(str(receipt).encode("utf-8")).hexdigest().encode("ascii") + b"\n"


def hold_writers(home: Path, receipt: Path) -> None:
    if not copying.create_private_exclusive(follow.reconciliation_hold_path(home), _hold_bytes(receipt)):
        raise ValueError("another reconciliation admission hold already exists")


def verify_hold(home: Path, receipt: Path) -> bool:
    current = convergence._read_file(follow.reconciliation_hold_path(home), 65)
    if current is None:
        return False
    if current != _hold_bytes(receipt):
        raise ValueError("reconciliation admission hold does not match the pending receipt")
    return True


def release_writers(home: Path, receipt: Path) -> None:
    if verify_hold(home, receipt):
        hold = follow.reconciliation_hold_path(home)
        hold.unlink()
        copying._sync_directory(hold.parent)


def read_receipt(home: Path, journal: dict[str, Any]) -> tuple[Path, bytes, dict[str, Any]]:
    migration_id = journal["migrationId"]
    value = journal.get("pendingReconciliation")
    if not isinstance(value, str):
        raise ValueError("invalid pending reconciliation receipt")
    path = Path(value)
    if (
        path.name != "receipt.json" or not path.parent.name.startswith("late-reconciliation-")
        or path.parent.parent != states.migration_dir(home, migration_id)
    ):
        raise ValueError("pending reconciliation receipt is outside its migration")
    raw = convergence._read_file(path, convergence._LATE_JOURNAL_BYTES)
    if raw is None:
        raise ValueError("pending reconciliation receipt is unavailable")
    receipt = json.loads(raw)
    if (
        not isinstance(receipt, dict) or receipt.get("schema") != _RECEIPT_SCHEMA
        or receipt.get("version") != 1 or receipt.get("migrationId") != migration_id
        or not isinstance(receipt.get("applied"), list)
    ):
        raise ValueError("invalid pending reconciliation receipt")
    verify_hold(home, path)
    return path, raw, receipt


def exchanges(receipt: dict[str, Any]) -> list[Any]:
    pending = receipt.get("pending")
    return [*receipt["applied"], *([pending] if pending is not None else [])]


def observe(home: Path, journal: dict[str, Any], pairs: list[records.Pair]) -> dict[str, Any]:
    path, raw, receipt = read_receipt(home, journal)
    index = {str(pair.legacy): pair for pair in pairs}
    confirmed: dict[str, Any] = {}
    pending = receipt.get("pending")
    baseline = journal.get("reconciled", {})
    if not isinstance(baseline, dict):
        raise ValueError("invalid reconciliation index")
    for row in exchanges(receipt):
        if not isinstance(row, dict) or not isinstance(row.get("legacy"), str):
            raise ValueError("invalid reconciliation exchange")
        pair = index.get(row["legacy"])
        if pair is None or row.get("selected") != str(pair.selected):
            raise ValueError("reconciliation exchange is outside the selected map")
        after = row.get("sha256After")
        if not isinstance(after, str) or not convergence._DIGEST.fullmatch(after):
            raise ValueError("invalid reconciliation write fingerprint")
        if row is not pending and baseline.get(str(pair.legacy)) == {
            "selected": str(pair.selected), "sha256": after, "receipt": str(path),
        }:
            # This exchange was already indexed durably. A newer edit is independent.
            continue
        old = row.get("before")
        if not isinstance(old, dict) or "selected" not in old:
            raise ValueError("invalid reconciliation preimage")
        selected = records.read(pair.selected)
        observation = selected.evidence() if selected is not None else None
        if row is pending and observation == old["selected"]:
            continue
        if selected is None or selected.digest != after:
            raise ValueError("the uncertain write no longer matches either recorded state")
        confirmed[str(pair.legacy)] = {
            "selected": str(pair.selected), "sha256": after, "receipt": str(path),
            "observation": observation,
        }
    fingerprint = hashlib.sha256(copying.json_bytes([hashlib.sha256(raw).hexdigest(), confirmed])).hexdigest()
    return {"fingerprint": fingerprint, "receipt": str(path), "confirmed": confirmed, "record": receipt}


def commit(home: Path, journal: dict[str, Any], evidence: dict[str, Any]) -> None:
    baseline = journal.setdefault("reconciled", {})
    if not isinstance(baseline, dict):
        raise ValueError("invalid reconciliation index")
    for legacy, row in evidence["confirmed"].items():
        baseline[legacy] = {key: value for key, value in row.items() if key != "observation"}
    record = evidence["record"]
    record["settlement"] = {
        "at": states.utc_now(), "fingerprint": evidence["fingerprint"],
        "confirmed": evidence["confirmed"],
    }
    copying.write_json_private(Path(evidence["receipt"]), record)
    states.write_journal(home, journal)
    release_writers(home, Path(evidence["receipt"]))
    journal.pop("pendingReconciliation")
    states.write_journal(home, journal)
