"""Explicit, journaled reconciliation without changing the selected footprint."""

from __future__ import annotations

import hashlib
import os
import secrets
import tempfile
from pathlib import Path
from typing import Any

from . import footprint_convergence as convergence
from . import footprint_disposition_history_report as history
from . import footprint_follow as follow
from . import footprint_migration_copy as copying
from . import footprint_migration_detach as detached
from . import footprint_migration_processes as processes
from . import footprint_migration_state as states
from . import footprint_reconciliation_custody as custody
from . import footprint_reconciliation_pending as pending
from . import footprint_reconciliation_records as records
from .atomic_no_replace import move_no_replace

_MODE = {"action": "footprint-reconcile", "mode": "reconcile"}
_COPYABLE = {"legacy-only", "legacy-created"}


def _entry(pair: records.Pair) -> tuple[dict[str, Any], records.File | None]:
    legacy, selected = records.read(pair.legacy), records.read(pair.selected)
    return {
        "legacy": str(pair.legacy), "selected": str(pair.selected),
        "state": records.pair_state(pair, legacy, selected),
        "before": {
            "legacy": None if legacy is None else legacy.evidence(),
            "selected": None if selected is None else selected.evidence(),
        },
    }, legacy


def _refusal(home: Path, journal: dict[str, Any], *, fence: str | None) -> dict[str, Any] | None:
    if follow.reconciliation_held(home) and "pendingReconciliation" not in journal:
        return {"reason": "unattributed-reconciliation-hold"}
    if detached.runner_dir(home).is_symlink() or custody.pending_runner(home):
        return {"reason": "migration-runner-unsettled"}
    if fence is None:
        if os.path.lexists(states.suite_root(home) / "maintenance"):
            return {"reason": "maintenance-held"}
        if (description := follow.describe_fence(home))["state"] != "absent":
            return {"reason": "write-fence-present", "writeFence": description}
    elif (current := follow.read_fence(home)) is None or (
        current["migrationId"], current["pid"],
    ) != (fence, os.getpid()):
        return {"reason": "reconciliation-fence-lost"}
    if os.path.lexists(follow.recovery_path(home)):
        return {"reason": "selector-recovery-record-present"}
    blockers = custody.original_writers(home, journal.get("reconciliationCustody"))
    if blockers is None:
        return {"reason": "legacy-writer-custody-unproved"}
    if blockers:
        return {"reason": "legacy-writers-may-still-run", "writers": blockers}
    return None


def _plan(
    home: Path, enumerator: processes.Enumerator, *, fence: str | None = None,
    settle: bool = False, include_history: bool = False,
) -> tuple[dict[str, Any], list[records.Pair]]:
    result: dict[str, Any] = {**_MODE, "ready": False}
    if follow._selector(home) != "new":
        return {**result, "reason": "new-footprint-not-selected"}, []
    try:
        mid, journal, roots = convergence._late_origin(home)
        if journal.get("state") != "applied":
            return {**result, "reason": "forward-migration-not-applied"}, []
        interrupted = None
        if "pendingReconciliation" in journal:
            try:
                _, _, receipt = pending.read_receipt(home, journal)
                interrupted = pending.exchanges(receipt)
            except (OSError, ValueError) as error:
                return {**result, "reason": "reconciliation-unsettled",
                        "receipt": journal["pendingReconciliation"], "settlementError": str(error)}, []
        pairs, unsupported = records.pairs(home, journal, roots, interrupted=interrupted)
        findings = [_entry(pair)[0] for pair in pairs]
        result.update(migrationId=mid, findings=findings, unsupported=unsupported)
        if include_history and (observed := history.inspect(home, journal, roots)):
            result["dispositionHistory"] = observed
        if refusal := _refusal(home, journal, fence=fence):
            return {**result, **refusal}, []
        targets = {home / ".agent-worktrees", states.suite_root(home) / "apps" / "agent-worktrees"}
        for _, legacy, selected in convergence._late_projects(roots):
            targets.update((Path(legacy), Path(selected)))
        if writers := custody.current_writers(home, sorted(targets), fence or "", enumerator):
            return {**result, "reason": "writers-still-running", "writers": writers}, []
        if "pendingReconciliation" in journal:
            result.update(reason="reconciliation-unsettled", receipt=journal["pendingReconciliation"])
            try:
                evidence = pending.observe(home, journal, pairs)
            except (OSError, ValueError) as error:
                return {**result, "settlementError": str(error)}, []
            if not settle:
                return {**result, "settlementFingerprint": evidence["fingerprint"]}, []
            return {**result, "ready": True, "fingerprint": evidence["fingerprint"]}, pairs
        if settle:
            return {**result, "reason": "no-pending-reconciliation"}, []
    except (OSError, ValueError, follow.WriterLeaseScanError) as error:
        return {**result, "reason": "reconciliation-evidence-unavailable", "detail": str(error)}, []
    eligible = [pair for pair, row in zip(pairs, findings) if row["state"] in _COPYABLE]
    if not eligible:
        return {**result, "reason": "no-uncontested-late-writes"}, []
    fingerprint = hashlib.sha256(copying.json_bytes([mid, findings, unsupported])).hexdigest()
    return {**result, "ready": True, "fingerprint": fingerprint}, eligible


class DestinationAppeared(ValueError):
    """Exclusive publication refused without replacing or creating the destination."""


def _publish(pair: records.Pair, source: records.File, old: dict[str, Any] | None) -> None:
    # Do not change permissions of existing destination directories.
    directories = []
    current = pair.selected.parent
    while not current.exists():
        directories.append(current)
        current = current.parent
    for directory in reversed(directories):
        directory.mkdir(mode=0o700)
    staged = copying._write_staged(pair.selected, source.data)
    try:
        if os.name == "posix":
            os.chmod(staged, source.mode & (int(old["mode"]) if old else 0o777))
        if old is None:
            try:
                move_no_replace(staged, pair.selected)
            except FileExistsError as error:
                raise DestinationAppeared(f"selected destination appeared: {pair.selected}") from error
        else:
            copying.replace_with_retry(staged, pair.selected)
        copying._sync_directory(pair.selected.parent)
        copying._sync_new_entries(directories)
    finally:
        staged.unlink(missing_ok=True)


def _apply(
    home: Path, actual: dict[str, Any], pairs: list[records.Pair], fence: str,
) -> dict[str, Any]:
    base = states.migration_dir(home, actual["migrationId"])
    mid, journal, _ = convergence._late_origin(home)
    if mid != actual["migrationId"] or journal.get("state") != "applied":
        raise ValueError("the applied migration changed")
    baseline = journal.setdefault("reconciled", {})
    if not isinstance(baseline, dict):
        raise ValueError("invalid reconciliation index")
    folder = Path(tempfile.mkdtemp(prefix="late-reconciliation-", dir=base))
    path = folder / "receipt.json"
    receipt: dict[str, Any] = {
        "schema": "copilot-extensions.footprint-reconciliation", "version": 1,
        "state": "prepared", "migrationId": actual["migrationId"],
        "fingerprint": actual["fingerprint"], "startedAt": states.utc_now(),
        "findings": actual["findings"], "applied": [],
    }
    copying.write_json_private(path, receipt)
    journal.update(schema=states.RECONCILED_JOURNAL_SCHEMA, version=2)
    journal["pendingReconciliation"] = str(path)
    states.write_journal(home, journal)
    observations = {item["legacy"]: item for item in actual["findings"]}
    attempted = False
    try:
        pending.hold_writers(home, path)
        for index, pair in enumerate(pairs):
            expected = observations[str(pair.legacy)]
            current, source = _entry(pair)
            if current != expected or source is None or follow._selector(home) != "new":
                raise ValueError(f"reconciliation evidence changed: {pair.legacy}")
            old = expected["before"]["selected"]
            if old is not None:
                target = records.read(pair.selected)
                if target is None or target.evidence() != old:
                    raise ValueError(f"selected destination changed: {pair.selected}")
                copying.write_private(folder / f"preimage-{index:04}", target.data)
            receipt["pending"] = {**expected, "sha256After": source.digest}
            copying.write_json_private(path, receipt)
            if not follow.renew_fence(home, fence, 120):
                raise ValueError("reconciliation write fence could not be renewed")
            if _entry(pair)[0] != expected:
                raise ValueError(f"reconciliation evidence changed: {pair.legacy}")
            attempted = True
            try:
                _publish(pair, source, old)
            except DestinationAppeared:
                attempted = False
                raise
            selected = records.read(pair.selected)
            if selected is None or selected.digest != source.digest:
                raise ValueError(f"selected write not verified: {pair.selected}")
            receipt["applied"].append({**receipt.pop("pending"), "after": selected.evidence()})
            copying.write_json_private(path, receipt)
            baseline[str(pair.legacy)] = {
                "selected": str(pair.selected), "sha256": selected.digest, "receipt": str(path),
            }
            states.write_journal(home, journal)
            attempted = False
    except (OSError, ValueError) as error:
        if not attempted:
            receipt.pop("pending", None)
        receipt.update(state="interrupted", error=str(error))
    else:
        receipt.update(state="completed", completedAt=states.utc_now())
    copying.write_json_private(path, receipt)
    if not attempted:
        pending.release_writers(home, path)
        journal.pop("pendingReconciliation")
        states.write_journal(home, journal)
    return {
        **actual, "outcome": "reconciled" if receipt["state"] == "completed" else "failed",
        "receipt": str(path), "applied": len(receipt["applied"]),
        **({"error": receipt["error"]} if "error" in receipt else {}),
    }


def _settle(home: Path, active: dict[str, Any], pairs: list[records.Pair]) -> dict[str, Any]:
    mid, journal, _ = convergence._late_origin(home)
    if mid != active["migrationId"] or follow._selector(home) != "new":
        raise ValueError("the applied migration changed")
    evidence = pending.observe(home, journal, pairs)
    if evidence["fingerprint"] != active["fingerprint"]:
        return {**active, "outcome": "refused", "reason": "settlement-changed"}
    pending.commit(home, journal, evidence)
    return {**{key: value for key, value in active.items() if key != "reason"},
            "outcome": "settled", "confirmed": len(evidence["confirmed"])}


def reconcile(
    home: Path, confirmation: str | None, owner: str | None, *,
    enumerator: processes.Enumerator = processes.enumerate_processes, settle: bool = False,
) -> dict[str, Any]:
    from .footprint_migration import Maintenance

    before, _ = _plan(
        home, enumerator, settle=settle, include_history=confirmation is None and not settle,
    )
    if confirmation is None:
        return {**before, "outcome": "preview"}
    if not before["ready"] or before["fingerprint"] != confirmation:
        return {**before, "outcome": "refused", "reason": before.get("reason", "reconciliation-changed")}
    owner = (owner or os.environ.get("COPILOT_AGENT_SESSION_ID", "")).strip()
    if not owner:
        return {**before, "outcome": "refused", "reason": "owner-session-required"}
    with detached._launch_lock(home) as held:
        if not held:
            return {**before, "outcome": "refused", "reason": "runner-launching"}
        current, _ = _plan(home, enumerator, settle=settle)
        if current.get("fingerprint") != confirmation:
            return {**current, "outcome": "refused", "reason": current.get("reason", "reconciliation-changed")}
        maintenance = Maintenance(home, owner, "reconcile proven late Worktrees writes")
        fence = "reconcile-" + secrets.token_hex(8)
        result = {**current, "outcome": "failed"}
        try:
            maintenance.enter(1200)
            if follow.describe_fence(home)["state"] != "absent":
                result.update(outcome="refused", reason="write-fence-present")
            else:
                follow.raise_fence(home, fence, 120)
                active, pairs = _plan(home, enumerator, fence=fence, settle=settle)
                if active.get("fingerprint") != confirmation:
                    result = {**active, "outcome": "refused", "reason": active.get("reason", "reconciliation-changed")}
                elif settle:
                    result = _settle(home, active, pairs)
                else:
                    result = _apply(home, active, pairs, fence)
        except (OSError, ValueError) as error:
            result.update(outcome="failed", error=str(error))
        finally:
            if maintenance.token is not None:
                try:
                    follow.lower_fence(home, fence)
                except OSError as error:
                    result.update(outcome="failed", fenceError=str(error))
                try:
                    result["maintenance"] = maintenance.release()
                    if not result["maintenance"]["released"]:
                        result.update(outcome="failed", reason="maintenance-release-refused")
                except (OSError, ValueError) as error:
                    result.update(outcome="failed", maintenanceError=str(error))
        return result
