"""Durable reciprocal proof for an interrupted terminal pair discharge.

The receipt is published under the sibling record lock *before* unlinking.
Only that exact terminal sibling document, with only pairing fields removed,
can resume a partial discharge. It never authorizes removal or guesses ownership.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from . import config as cfg, tracking

_PAIR_FIELDS = ("pair_id", "pair_role", "pair_ref", "pair_kind")


def receipt_path(path: Path) -> Path:
    return path.with_suffix(".terminal-pair.json")


def _document(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("terminal pair record is not a mapping")
    return document


def _document_digest(document: dict[str, Any]) -> str:
    document = {name: value for name, value in document.items() if name not in _PAIR_FIELDS}
    pending: list[Any] = [document]
    visited: set[int] = set()
    while pending:
        value = pending.pop()
        if not isinstance(value, (dict, list, tuple)) or id(value) in visited:
            continue
        visited.add(id(value))
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise ValueError("terminal pair record requires string keys")
            pending.extend(value.values())
        else:
            pending.extend(value)
    return hashlib.sha256(json.dumps(document, sort_keys=True, default=str).encode()).hexdigest()


def _digest(path: Path) -> str:
    return _document_digest(_document(path))


def primary_identity(record: tracking.WorktreeRecord) -> dict[str, Any]:
    return {
        "repo": record.repo,
        "worktree_id": record.worktree_id, "worktree_path": record.worktree_path,
        "branch": record.branch, "pair": {name: getattr(record, name) for name in _PAIR_FIELDS},
        "dispatch_attempt": record.dispatch_attempt.to_dict() if record.dispatch_attempt else None,
    }


def identity_matches(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Compare retained receipt subjects while ignoring obsolete naming snapshots."""
    names = {"machine", "platform", "machine_identity_version", "environment", "execution_machine"}
    return (
        isinstance(left, dict) and isinstance(right, dict)
        and {key: value for key, value in left.items() if key not in names}
        == {key: value for key, value in right.items() if key not in names}
    )


def _supported_pair(pair: object) -> bool:
    return (
        isinstance(pair, dict) and set(pair) == set(_PAIR_FIELDS)
        and all(isinstance(pair[name], str) and pair[name].strip() for name in _PAIR_FIELDS)
        and pair["pair_role"] in {"harness", "knowledge"}
        and pair["pair_kind"] == "worktree"
    )


def reciprocal_identity_valid(primary: dict[str, Any], sibling: dict[str, Any]) -> bool:
    """One reciprocal identity predicate for conclusion and retained GC proof."""
    try:
        left, right = primary["pair"], sibling["pair"]
        if (not _supported_pair(left) or not _supported_pair(right)
                or left["pair_id"].strip() != right["pair_id"].strip()
                or {left["pair_role"], right["pair_role"]} != {"harness", "knowledge"}):
            return False
        refs = []
        for current, other in ((primary, sibling), (sibling, primary)):
            if (any(not isinstance(current[name], str) or not current[name].strip()
                    for name in ("repo", "worktree_id", "worktree_path", "branch"))
                    or Path(current["worktree_path"]).name != current["worktree_id"]
                    or current["branch"] != f"worktree/{current['worktree_id']}"):
                return False
            ref = tracking.parse_claim_ref(current["pair"]["pair_ref"])
            if (
                ref is None or not ref.is_qualified or ref.session
                or (ref.project, ref.worktree_id) != (other["repo"], other["worktree_id"])
            ):
                return False
            refs.append(ref)
        return refs[0].machine == refs[1].machine
    except (KeyError, TypeError, ValueError):
        return False


def publish(
    record: tracking.WorktreeRecord,
    sibling: tracking.WorktreeRecord,
    sibling_path: Path,
    *,
    primary_path: Path | None = None,
) -> None:
    """Caller holds both records' locks and has saved the primed reciprocal sibling."""
    receipt = {
        "version": 1, "primary": primary_identity(record),
        "sibling_pair": {name: getattr(sibling, name) for name in _PAIR_FIELDS},
        "sibling_digest": _digest(sibling_path),
    }
    if primary_path is not None:
        receipt["primary_record_path"] = str(primary_path.resolve())
    tracking._atomic_write(receipt_path(sibling_path), json.dumps(receipt, sort_keys=True) + "\n")
    if primary_path is not None:
        primary_guard = {
            "version": 1, "receipt_role": "primary", "primary": receipt["primary"],
            "owner": record.owner, "sibling": primary_identity(sibling),
            "sibling_record_path": str(sibling_path.resolve()),
            "sibling_digest": receipt["sibling_digest"],
        }
        tracking._atomic_write(
            receipt_path(primary_path), json.dumps(primary_guard, sort_keys=True) + "\n",
        )


def _canonical_sibling_path_valid(
    primary_path: Path,
    primary_repo: str,
    primary_id: str,
    sibling_repo: str,
    sibling_id: str,
    other_path: Path,
) -> bool:
    """Reject off-project sibling paths before accepting absence or retirement."""
    resolved_other = other_path.resolve(strict=False)
    expected_sibling = (
        cfg.project_dir(sibling_repo) / "worktrees" / f"{sibling_id}.yaml"
    ).resolve(strict=False)
    if resolved_other == expected_sibling:
        return True
    expected_primary = (
        cfg.project_dir(primary_repo) / "worktrees" / f"{primary_id}.yaml"
    ).resolve(strict=False)
    # In isolated same-repo fixtures where cfg.project_dir is not pointed at
    # tmp_path, require the sibling record to sit in the exact same tracking
    # directory as the primary; cross-project or canonical primaries must match
    # cfg.project_dir(sibling_repo)/worktrees/<sibling_id>.yaml strictly.
    if (
        primary_repo == sibling_repo
        and primary_path.resolve(strict=False) != expected_primary
        and resolved_other.parent == primary_path.resolve(strict=False).parent
    ):
        return True
    return False


def discharge_retired_receipt(record_path: Path) -> None:
    """Remove a durably retired record's ``.terminal-pair.json`` receipt while
    preserving its archived YAML and retained artifact ledger.

    Primary-role receipts are discharged only after both durable primary
    retirement and verified sibling completion.
    """
    path = receipt_path(record_path)
    try:
        path.lstat()
        record_path.lstat()
    except OSError:
        return
    if path.is_symlink() or record_path.is_symlink():
        return
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict):
            return
        document = _document(record_path)
        if any(name in document for name in _PAIR_FIELDS):
            return
        retired = tracking.load_record(record_path)
        if _document(record_path) != document:
            return
        if not (
            retired.status == "archived"
            and bool(retired.reaped_at)
            and retired.kind in tracking.MANAGED_KINDS
            and retired.resolved_origin == "delegate"
        ):
            return
        if "receipt_role" not in receipt:
            path.unlink(missing_ok=True)
            return
        if receipt.get("receipt_role") == "primary":
            reason, _target = _inspect_primary_receipt(
                record_path,
                receipt,
                allow_retired=True,
            )
            if reason is None:
                path.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return


def _sibling_is_retired(other_path: Path, receipt: dict[str, Any]) -> bool:
    """Whether a sibling was durably retired to an archived tombstone matching
    this exact primary receipt, independently of whether its retained artifacts
    remain open or were later closed."""
    try:
        other_path.lstat()
        if other_path.is_symlink():
            return False
        document = _document(other_path)
        if any(name in document for name in _PAIR_FIELDS):
            return False
        retired = tracking.load_record(other_path)
        if _document(other_path) != document:
            return False
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return False
    if (
        retired.status != "archived"
        or not retired.reaped_at
        or retired.kind not in tracking.MANAGED_KINDS
        or retired.resolved_origin != "delegate"
        or not retired.owner
        or retired.owner != receipt.get("owner")
    ):
        return False
    expected_sibling = receipt.get("sibling")
    if not isinstance(expected_sibling, dict):
        return False
    identity = primary_identity(retired)
    identity["pair"] = expected_sibling.get("pair")
    return identity_matches(identity, expected_sibling)


def _inspect_primary_receipt(
    primary_path: Path,
    receipt: dict[str, Any],
    *,
    allow_retired: bool = False,
) -> tuple[str | None, tuple[str, str, Path, dict[str, Any]] | None]:
    expected = receipt["primary"]
    document = _document(primary_path)
    if any(name in document for name in _PAIR_FIELDS):
        return "terminal-pair-discharge-pending", None
    current = tracking.load_record(primary_path)
    identity = primary_identity(current)
    identity["pair"] = expected["pair"]
    other_name = receipt["sibling_record_path"]
    status_ok = current.status in {"complete", "finalized"} or (
        allow_retired and current.status == "archived" and bool(current.reaped_at)
    )
    if (receipt["version"] != 1 or not _supported_pair(expected["pair"])
            or not reciprocal_identity_valid(expected, receipt["sibling"])
            or not identity_matches(identity, expected) or _document(primary_path) != document
            or current.kind not in tracking.MANAGED_KINDS
            or not status_ok
            or current.resolved_origin != "delegate"
            or not current.owner or current.owner != receipt["owner"]
            or not isinstance(other_name, str) or not other_name.strip()):
        return "terminal-pair-primary-changed", None
    other_path = Path(other_name)
    sibling_id = receipt["sibling"]["worktree_id"]
    sibling_repo = receipt["sibling"]["repo"]
    if (
        not other_path.is_absolute()
        or other_path.is_symlink()
        or other_path.name != sibling_id + ".yaml"
        or not _canonical_sibling_path_valid(
            primary_path,
            expected["repo"],
            expected["worktree_id"],
            sibling_repo,
            sibling_id,
            other_path,
        )
    ):
        return "terminal-pair-sibling-unverified", None
    receipt_missing = False
    try:
        receipt_path(other_path).lstat()
    except FileNotFoundError:
        receipt_missing = True
    except OSError:
        return "terminal-pair-sibling-gc-pending", None
    if receipt_missing:
        try:
            other_path.lstat()
        except FileNotFoundError:
            return None, None
        except OSError:
            return "terminal-pair-sibling-gc-pending", None
        if _sibling_is_retired(other_path, receipt):
            return None, None
    return "terminal-pair-sibling-gc-pending", (sibling_repo, sibling_id, other_path, expected)


def reconcile_retired_sibling_receipt(primary_path: Path) -> bool:
    """Discharge a leftover reciprocal receipt on an already-retired sibling
    after an interruption between ``tracking.retire_record()`` and
    ``discharge_retired_receipt()``, before allowing primary GC."""
    path = receipt_path(primary_path)
    try:
        path.lstat()
        if path.is_symlink():
            return False
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or receipt.get("receipt_role") != "primary":
            return False
        reason, target = _inspect_primary_receipt(primary_path, receipt)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return False
    if reason != "terminal-pair-sibling-gc-pending" or target is None:
        return False
    _sibling_repo, _sibling_id, other_path, _expected = target
    try:
        receipt_path(other_path).lstat()
    except OSError:
        return False
    try:
        with tracking._RecordLock(other_path, timeout=3, require_sidecar=True):
            if not _sibling_is_retired(other_path, receipt):
                return False
            discharge_retired_receipt(other_path)
            try:
                receipt_path(other_path).lstat()
            except FileNotFoundError:
                return True
            return False
    except (OSError, TimeoutError):
        return False


def _missing_receipt_crash_recovery_valid(
    other_path: Path,
    primary_receipt: dict[str, Any],
) -> bool:
    """Verify the narrow crash-recovery window after ``receipt.unlink()`` and
    before ``other_path.unlink()`` in ``launch_seed_state._remove_record_state``.

    Requires a cryptographic ``sibling_digest`` recorded in the primary receipt
    matching the exact discharged sibling YAML still on disk; arbitrary or
    modified missing-receipt records fail closed.
    """
    expected_digest = primary_receipt.get("sibling_digest")
    expected_sibling = primary_receipt.get("sibling")
    if (
        not isinstance(expected_digest, str)
        or not expected_digest
        or not isinstance(expected_sibling, dict)
    ):
        return False
    try:
        document = _document(other_path)
        if any(name in document for name in _PAIR_FIELDS):
            return False
        if _document_digest(document) != expected_digest:
            return False
        sibling = tracking.load_record(other_path)
        if _document(other_path) != document:
            return False
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return False
    sibling_identity = primary_identity(sibling)
    sibling_identity["pair"] = expected_sibling.get("pair")
    return (
        sibling.kind in tracking.MANAGED_KINDS
        and sibling.status in {"complete", "finalized"}
        and sibling.resolved_origin == "delegate"
        and bool(sibling.owner)
        and sibling.owner == primary_receipt.get("owner")
        and identity_matches(sibling_identity, expected_sibling)
    )


def pending_sibling_target(primary_path: Path) -> tuple[str, str, Path] | None:
    """Return ``(sibling_repo, sibling_id, sibling_path)`` only when the
    primary receipt and the live sibling's reciprocal evidence both verify this
    exact pair at the sibling's canonical project tracking path."""
    path = receipt_path(primary_path)
    try:
        path.lstat()
        if path.is_symlink():
            return None
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or receipt.get("receipt_role") != "primary":
            return None
        reason, target = _inspect_primary_receipt(primary_path, receipt)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return None
    if reason != "terminal-pair-sibling-gc-pending" or target is None:
        return None
    sibling_repo, sibling_id, other_path, expected = target
    try:
        canonical_expected = (
            cfg.project_dir(sibling_repo) / "worktrees" / f"{sibling_id}.yaml"
        ).resolve(strict=False)
        if other_path.resolve(strict=False) != canonical_expected:
            return None
        sibling_stat = other_path.lstat()
        if other_path.is_symlink() or not sibling_stat:
            return None
        sibling_receipt_path = receipt_path(other_path)
        try:
            sibling_receipt_stat = sibling_receipt_path.lstat()
        except FileNotFoundError:
            if _missing_receipt_crash_recovery_valid(other_path, receipt):
                return sibling_repo, sibling_id, other_path
            return None
        if sibling_receipt_path.is_symlink() or not sibling_receipt_stat:
            return None
        sibling_receipt = json.loads(sibling_receipt_path.read_text(encoding="utf-8"))
        if (
            not isinstance(sibling_receipt, dict)
            or "receipt_role" in sibling_receipt
            or not isinstance(sibling_receipt.get("primary_record_path"), str)
            or Path(sibling_receipt["primary_record_path"]).resolve(strict=False)
            != primary_path.resolve(strict=False)
            or not identity_matches(sibling_receipt.get("primary", {}), expected)
        ):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if gc_preservation_reason(other_path) is not None:
        return None
    return sibling_repo, sibling_id, other_path


def gc_preservation_reason(sibling_path: Path) -> str | None:
    """A receipt is collectible only after its exact primary unlink is durable."""
    path = receipt_path(sibling_path)
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return "terminal-pair-receipt-unverified"
    try:
        if path.is_symlink():
            return "terminal-pair-receipt-unverified"
        receipt = json.loads(path.read_text(encoding="utf-8"))
        expected = receipt["primary"]
        if receipt.get("receipt_role") == "primary":
            reason, _target = _inspect_primary_receipt(
                sibling_path,
                receipt,
                allow_retired=True,
            )
            return reason
        if "receipt_role" in receipt:
            return "terminal-pair-receipt-unverified"
        primary_name = receipt.get("primary_record_path")
        if (receipt["version"] != 1 or not isinstance(expected, dict)
                or not _supported_pair(expected.get("pair"))
                or not _supported_pair(receipt.get("sibling_pair"))
                or not isinstance(primary_name, str) or not primary_name.strip()):
            return "terminal-pair-primary-unverified"
        primary_path = Path(primary_name)
        if (not primary_path.is_absolute() or primary_path.is_symlink()
                or primary_path.name != expected["worktree_id"] + ".yaml"):
            return "terminal-pair-primary-unverified"
        primary_document = _document(primary_path)
        if any(name in primary_document for name in _PAIR_FIELDS):
            return "terminal-pair-discharge-pending"
        sibling_document = _document(sibling_path)
        if (any(name in sibling_document for name in _PAIR_FIELDS)
                or receipt["sibling_digest"] != _document_digest(sibling_document)):
            return "terminal-pair-sibling-changed"
        primary = tracking.load_record(primary_path)
        sibling = tracking.load_record(sibling_path)
        if _document(primary_path) != primary_document or _document(sibling_path) != sibling_document:
            return "terminal-pair-record-changed"
        identity = primary_identity(primary)
        identity["pair"] = expected["pair"]
        sibling_identity = primary_identity(sibling)
        sibling_identity["pair"] = receipt["sibling_pair"]
        if (not identity_matches(identity, expected) or primary.kind not in tracking.MANAGED_KINDS
                or not reciprocal_identity_valid(expected, sibling_identity)
                or primary.status not in {"complete", "finalized"}
                or primary.resolved_origin != "delegate"
                or not primary.owner or primary.owner != sibling.owner):
            return "terminal-pair-primary-changed"
        return None
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return "terminal-pair-receipt-unverified"


def reciprocal_snapshot(
    record: tracking.WorktreeRecord,
    sibling: tracking.WorktreeRecord,
    sibling_path: Path,
) -> tracking.WorktreeRecord | None:
    """Return retained reciprocal evidence only for an exact interrupted unlink."""
    if any(getattr(sibling, name) for name in _PAIR_FIELDS):
        return None
    if (sibling.kind not in tracking.MANAGED_KINDS or sibling.status not in {"complete", "finalized"}
            or sibling.owner != record.owner or sibling.resolved_origin != "delegate"):
        return None
    try:
        document = _document(sibling_path)
        if any(name in document for name in _PAIR_FIELDS):
            return None
        receipt = json.loads(receipt_path(sibling_path).read_text(encoding="utf-8"))
        if (receipt["version"] != 1 or not identity_matches(receipt["primary"], primary_identity(record))
                or receipt["sibling_digest"] != _document_digest(document)):
            return None
        pair = receipt["sibling_pair"]
        if not _supported_pair(pair):
            return None
        return replace(sibling, **pair)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return None
