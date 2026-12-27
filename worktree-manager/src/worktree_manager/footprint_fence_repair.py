"""Preview and quarantine one provably orphaned migration fence."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from . import footprint_fence_owner as owners
from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_detach as detached
from . import footprint_migration_state as states

_MODE = {"action": "footprint-migrate", "mode": "repair-fence"}
_GONE = {"exited", "reused"}


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _maintenance_block(home: Path) -> str | None:
    marker = states.suite_root(home) / "maintenance"
    if _present(marker):
        return "maintenance-held"
    notice = marker.with_suffix(".json")
    if not _present(notice):
        return None
    if copying.indirect(notice) or not notice.is_file():
        return "maintenance-uncertain"
    try:
        with notice.open("rb") as stream:
            data = json.loads(stream.read(16384))
    except ValueError:
        return "maintenance-uncertain"
    return None if isinstance(data, dict) and data.get("status") == "complete" else "maintenance-uncertain"


def _runner_block(home: Path, owner_state: str) -> str | None:
    path = detached.runner_dir(home) / "state.json"
    if not _present(path):
        return None
    if copying.indirect(path) or not path.is_file():
        return "runner-uncertain"
    record = detached.read_state(home) or {}
    status = record.get("status")
    if record.get("version") == 1 and status == "finished":
        return None
    pid, started = record.get("pid"), record.get("pidStarted")
    if (record.get("version") == 1 and status == "running" and owner_state in _GONE
            and type(pid) is int and type(started) is int and started >= 0):
        state = owners.process_state(pid, str(started))
        if state in _GONE:
            return None
        if state == "live":
            return "runner-active"
    return "runner-uncertain"


def _stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _observe(home: Path, *, maintenance_owned: bool = False) -> dict[str, Any]:
    path = follow.folder(home) / "fence"
    report: dict[str, Any] = {**_MODE, "ready": False}
    for location in (path.parent, detached.runner_dir(home)):
        if copying.first_indirect(home, location) is not None:
            return {**report, "reason": "indirect-state-path"}
    report["writeFence"] = description = follow.describe_fence(home)
    if not _present(path):
        return {**report, "reason": "fence-absent"}
    if not maintenance_owned and (block := _maintenance_block(home)):
        return {**report, "reason": block}
    if follow.fence_file_id(path) is None:
        return {**report, "reason": "fence-object-unproved"}
    stamp = _stamp(path)
    owner = owners.read(path)
    if owner is None:
        return {**report, "reason": "fence-owner-unproved"}
    if "pid" in description and (
        description["pid"], description["migrationId"],
    ) != (owner["pid"], owner["migrationId"]):
        return {**report, "reason": "fence-owner-mismatch"}
    state = owners.state(owner)
    report["owner"] = {
        "pid": owner["pid"], "start": owner["start"],
        "migrationId": owner["migrationId"], "state": state,
    }
    if block := _runner_block(home, state):
        return {**report, "reason": block}
    if state not in _GONE:
        return {**report, "reason": f"fence-owner-{state}"}
    try:
        with path.open("rb") as stream:
            payload = stream.read(4097)
        digest = hashlib.sha256(payload).hexdigest() if len(payload) <= 4096 else None
    except OSError:
        digest = None
    if _stamp(path) != stamp or owners.read(path) != owner:
        return {**report, "reason": "fence-changed"}
    fingerprint = hashlib.sha256(copying.json_bytes([str(path), stamp, owner, digest])).hexdigest()
    return {**report, "ready": True, "fingerprint": fingerprint, "sha256": digest}


def _quarantine(home: Path, before: dict[str, Any]) -> dict[str, Any]:
    source = follow.folder(home) / "fence"
    identity = follow.fence_file_id(source)
    directory = Path(tempfile.mkdtemp(prefix="fence-quarantine-", dir=source.parent))
    destination, receipt = directory / "fence", directory / "receipt.json"
    record = {
        "schema": "copilot-extensions.footprint-fence-repair", "version": 1,
        "before": before, "action": "quarantine", "source": str(source),
        "destination": str(destination), "preparedAt": states.utc_now(),
        "outcome": "prepared",
    }
    copying.write_json_private(receipt, record)
    result = {**before, "receipt": str(receipt), "quarantine": str(destination)}
    try:
        current = _observe(home, maintenance_owned=True)
        if current.get("fingerprint") != before["fingerprint"]:
            record.update(outcome="refused", after=current)
            copying.write_json_private(receipt, record)
            return {**result, "outcome": "refused", "reason": "fence-changed"}
        os.rename(source, destination)
        copying._sync_directory(directory)
        copying._sync_directory(source.parent)
        after = follow.describe_fence(home)
        if after["state"] != "absent" or follow.fence_file_id(destination) != identity:
            raise OSError("the quarantine move could not be verified")
        # Preserve the witness links and any independent selector-recovery marker.
        record.update(outcome="repaired", after=after, completedAt=states.utc_now())
        copying.write_json_private(receipt, record)
    except OSError as error:
        # The prepared receipt still locates the original object if the move completed.
        return {**result, "outcome": "failed", "error": str(error)}
    return {**result, "outcome": "repaired", "after": after}


def repair(home: Path, confirmation: str | None, owner_session: str | None = None) -> dict[str, Any]:
    """Preview without taking a lock; confirm under both established exclusions."""
    from .footprint_migration import Maintenance

    try:
        before = _observe(home)
        if confirmation is None:
            return {**before, "outcome": "preview"}
        if not before["ready"]:
            return {**before, "outcome": "refused"}
        if before["fingerprint"] != confirmation:
            return {**before, "outcome": "refused", "reason": "fence-changed"}
        owner_session = (owner_session or os.environ.get("COPILOT_AGENT_SESSION_ID", "")).strip()
        if not owner_session:
            return {**before, "outcome": "refused", "reason": "owner-session-required"}
        with detached._launch_lock(home) as held:
            if not held:
                return {**before, "outcome": "refused", "reason": "runner-launching"}
            current = _observe(home)
            if current.get("fingerprint") != confirmation:
                return {**current, "outcome": "refused", "reason": current.get("reason", "fence-changed")}
            maintenance = Maintenance(home, owner_session, "quarantine one confirmed orphaned migration fence")
            result = {**current, "outcome": "failed"}
            try:
                maintenance.enter(120)
                result = _quarantine(home, current)
            except (FileExistsError, ValueError) as error:
                result.update(outcome="refused", reason="maintenance-enter-refused", error=str(error))
            except OSError as error:
                result["error"] = str(error)
            finally:
                if maintenance.token is not None:
                    try:
                        result["maintenance"] = maintenance.release()
                        if not result["maintenance"]["released"]:
                            result.update(outcome="failed", reason="maintenance-release-refused")
                    except (OSError, ValueError) as error:
                        result.update(outcome="failed", reason="maintenance-release-failed", error=str(error))
            return result
    except (OSError, ValueError) as error:
        return {**_MODE, "outcome": "failed", "error": str(error)}
