"""Operator-attested claim cleanup, separate from all wake-send custody."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast

from .queue_records import SpawnState, Status, TaskError
from .queue_task_recovery import _captured, _encoded, reconciliation_revision
from .waiter_claim_owner import (
    HELD,
    ClaimEvidence,
    ClaimOwner,
    ClaimOwnerUnavailable,
    WaiterClaimProvider,
)
from .waiter_claim_receipt import OriginalWaiterClaim
from .wake_recovery_target import HISTORY_LIMIT

if TYPE_CHECKING:
    from .queue import TaskQueue

PROTOCOL = "operator-attested-legacy-waiter-closeout/v1"
MAX_GENERATION = 2**63 - 1


def migrate(conn: sqlite3.Connection) -> None:
    # This receipt doubles as a cleanup-only outbox. Older drainer versions
    # cannot mistake its rows for prompts because they never read this table.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS legacy_waiter_closeouts ("
        "task_id TEXT NOT NULL, waiter_generation INTEGER NOT NULL,"
        "request TEXT NOT NULL, basis TEXT NOT NULL, state TEXT NOT NULL,"
        "created_at REAL NOT NULL, updated_at REAL NOT NULL, retry_at REAL NOT NULL, reason TEXT,"
        "PRIMARY KEY(task_id, waiter_generation))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_legacy_waiter_closeout_pending"
        " ON legacy_waiter_closeouts(retry_at, task_id, waiter_generation)"
        " WHERE state IN ('pending', 'attempted')"
    )


def _queue_identity(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT identity FROM workspace_queue_identity WHERE singleton=1"
    ).fetchone()
    if row is None or not re.fullmatch(r"[a-f0-9]{32}", row["identity"] or ""):
        raise TaskError("queue incarnation is not qualified")
    return str(row["identity"])


def _selector(task_id: str, generation: int, owner_ref: str) -> ClaimOwner:
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise TaskError("the original task ID is required")
    if type(generation) is not int or not 1 <= generation <= MAX_GENERATION:
        raise TaskError("the original positive waiter generation is required")
    return ClaimOwner.parse(owner_ref)


def _snapshot(
    queue: TaskQueue, conn: sqlite3.Connection, task_id: str, generation: int, owner: ClaimOwner,
    original: OriginalWaiterClaim | None,
) -> dict[str, Any]:
    captured = _captured(queue, conn, task_id)
    if any(len(value) > HISTORY_LIMIT for key, value in captured.items() if key != "task"):
        raise TaskError("retained history exceeds the bounded closeout view")
    task = captured["task"]
    waiters = captured["waiters"]
    matches = [row for row in waiters if row["generation"] == generation]
    reasons = []
    if task["status"] not in Status.TERMINAL:
        reasons.append("task is not terminal")
    if task["hold_reason"] is not None:
        reasons.append("task has an independent hold")
    if any(row["state"] in {"preparing", "active"} for row in waiters):
        reasons.append("a retained waiter is still active")
    if any(
        row["state"] in SpawnState.ACTIVE or row["native_release_pending"]
        or row["cooling_token"] is not None
        for row in captured["reservations"]
    ):
        reasons.append("an independent native execution reservation remains unsettled")
    waiter = matches[0] if len(matches) == 1 else None
    host = None
    if waiter is None or waiter["state"] != "retired" or waiter["kind"] != "process":
        reasons.append("exact retired legacy process waiter is unavailable")
    else:
        host = waiter["host"]
        selected = f"{owner.machine}/{owner.worktree}"
        if (
            not isinstance(host, str) or host.casefold() != owner.machine.casefold()
            or waiter["owner"] not in {selected, owner.ref}
            or waiter["resume_worktree"] not in {owner.worktree, selected, owner.ref}
            or type(waiter["task_generation"]) is not int
            or waiter["task_generation"] < 0
            or waiter["task_generation"] > task["generation"]
        ):
            reasons.append("retained waiter does not qualify the original workspace owner")
    if original is None:
        reasons.append("original detached launch claim receipt is required")
    elif waiter is None or not original.matches(waiter, owner):
        reasons.append("original launch receipt does not match the retained waiter and owner")
    wakes = [
        row for row in captured["run_waiter_wakes"] if row["waiter_generation"] == generation
    ]
    missing_receipt = not any(
        row["execution_send"] is not None or row["execution_send_state"] is not None
        or row.get("execution_send_detail") for row in wakes
    )
    if not missing_receipt:
        reasons.append("qualified or unresolved execution custody requires its original owner")
    if any(row["status"] not in {"stale", "failed"} for row in wakes):
        reasons.append("a waiter wake is not stale or failed")
    return {
        "queue_identity": _queue_identity(conn),
        "task_id": task_id, "task_status": task["status"], "task_generation": task["generation"],
        "waiter_generation": generation, "waiter_state": waiter["state"] if waiter else None,
        "waiter_task_generation": waiter["task_generation"] if waiter else None,
        "owner_ref": owner.ref, "host": host,
        "claim_ref": f"{task_id}:{generation}", "missing_qualified_send_receipt": missing_receipt,
        "wake_history": [{"id": row["id"], "status": row["status"], "attempts": row["attempts"]}
                         for row in wakes],
        "reasons": reasons, "dispatch_revision": reconciliation_revision(captured),
        "original_receipt": original.model_dump() if original else None,
    }


def _revision(snapshot: dict[str, Any], evidence: ClaimEvidence) -> str:
    return hashlib.sha256(_encoded({
        "protocol": PROTOCOL, "dispatch": snapshot, "claim": asdict(evidence),
    }).encode()).hexdigest()


def _read_receipt(conn: sqlite3.Connection, task_id: str, generation: int) -> sqlite3.Row | None:
    return cast(sqlite3.Row | None, conn.execute(
        "SELECT * FROM legacy_waiter_closeouts WHERE task_id=? AND waiter_generation=?",
        (task_id, generation),
    ).fetchone())


def _readback(
    row: sqlite3.Row, basis: dict[str, Any], owner: ClaimOwner, claims: WaiterClaimProvider,
) -> dict[str, Any]:
    expected = ClaimEvidence(**basis["claim"])
    owner_state = "unconfirmed"
    try:
        evidence = claims.observe(basis["host"], owner, basis["claim_ref"])
        if evidence.pins == expected.pins:
            owner_state = evidence.state
    except TaskError:
        pass
    complete = row["state"] == "settled" and owner_state == "released"
    return {
        "protocol": PROTOCOL, "task_id": row["task_id"],
        "waiter_generation": row["waiter_generation"],
        "queue_identity": basis["queue_identity"], "owner_ref": owner.ref,
        "claim_ref": basis["claim_ref"], "dispatch": row["state"],
        "workspace_claim": owner_state, "settled": complete, "reason": row["reason"],
    }


def inspect(
    queue: TaskQueue, task_id: str, generation: int, owner_ref: str,
    *, claims: WaiterClaimProvider, original: OriginalWaiterClaim | None = None,
) -> dict[str, Any]:
    owner = _selector(task_id, generation, owner_ref)
    with queue._connect() as conn:
        conn.execute("BEGIN")
        row = _read_receipt(conn, task_id, generation)
        if row is None:
            snapshot = _snapshot(queue, conn, task_id, generation, owner, original)
        else:
            basis = json.loads(row["basis"])
            if basis["owner_ref"] != owner.ref or basis["queue_identity"] != _queue_identity(conn):
                raise TaskError("closeout receipt belongs to a different owner or queue")
            if original is not None and basis.get("original_receipt") != original.model_dump():
                raise TaskError("closeout receipt belongs to a different historical claim")
    if row is not None:
        return _readback(row, basis, owner, claims)
    evidence = None
    if original is not None and not snapshot["reasons"]:
        try:
            evidence = claims.observe(snapshot["host"], owner, snapshot["claim_ref"])
            if evidence.pins != original.pins:
                snapshot["reasons"].append(
                    "current owner does not match the original claim receipt"
                )
                evidence = None
            elif evidence.state not in HELD:
                snapshot["reasons"].append("original claim is not held")
        except TaskError as exc:
            snapshot["reasons"].append(str(exc))
    allowed = evidence is not None and not snapshot["reasons"]
    return {
        "protocol": PROTOCOL, **{
            k: v for k, v in snapshot.items() if k not in {"dispatch_revision", "original_receipt"}
        },
        "claim": asdict(evidence) if evidence is not None else None,
        "eligible": allowed,
        "revision": _revision(snapshot, evidence) if allowed and evidence else None,
        "settled": False,
    }


def attest(
    queue: TaskQueue, task_id: str, generation: int, *, owner_ref: str, queue_identity: str,
    expected_revision: str, actor: str, reason: str, operator_attestation: bool,
    claims: WaiterClaimProvider, original: OriginalWaiterClaim,
    check_current: Callable[[], bool] = lambda: True,
) -> dict[str, Any]:
    owner = _selector(task_id, generation, owner_ref)
    if (
        operator_attestation is not True or not actor.strip() or not reason.strip()
        or len(actor) > 256 or len(reason) > 4096
        or not re.fullmatch(r"[a-f0-9]{64}", expected_revision)
    ):
        raise TaskError(
            "explicit operator attestation, actor, reason and preview revision are required"
        )
    request = _encoded({
        "owner_ref": owner.ref, "queue_identity": queue_identity,
        "revision": expected_revision, "actor": actor, "reason": reason,
        "original_receipt": original.model_dump(),
    })
    with queue._connect() as conn:
        conn.execute("BEGIN")
        if queue_identity != _queue_identity(conn):
            raise TaskError("queue incarnation changed")
        row = _read_receipt(conn, task_id, generation)
        if row is None:
            snapshot = _snapshot(queue, conn, task_id, generation, owner, original)
        elif row["request"] != request:
            raise TaskError("an attestation already exists for a different request")
    if row is not None:
        return _readback(row, json.loads(row["basis"]), owner, claims)
    if snapshot["reasons"]:
        raise TaskError("; ".join(snapshot["reasons"]))
    evidence = claims.observe(snapshot["host"], owner, snapshot["claim_ref"])
    if evidence.pins != original.pins:
        raise TaskError("current owner does not match the original claim receipt")
    if evidence.state not in HELD or _revision(snapshot, evidence) != expected_revision:
        raise TaskError("preview revision or held claim changed")
    if not check_current():
        raise TaskError("coordinator is draining; attestation was not recorded")
    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _snapshot(queue, conn, task_id, generation, owner, original)
        if current != snapshot:
            raise TaskError("task or waiter evidence changed during owner observation")
        row = _read_receipt(conn, task_id, generation)
        if row is not None:
            if row["request"] != request:
                raise TaskError("an attestation already exists for a different request")
        else:
            ts = queue._now(None)
            basis = _encoded({**snapshot, "claim": asdict(evidence)})
            conn.execute(
                "INSERT INTO legacy_waiter_closeouts"
                " (task_id, waiter_generation, request, basis, state, created_at, updated_at,"
                " retry_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
                (task_id, generation, request, basis, ts, ts, ts),
            )
            queue._audit(
                conn, task_id, ts=ts, from_status=snapshot["task_status"],
                to_status=snapshot["task_status"], worker=actor,
                note=f"operator-attested legacy waiter claim cleanup ({generation}): {reason}",
            )
    if row is not None:
        return _readback(row, json.loads(row["basis"]), owner, claims)
    return {
        "protocol": PROTOCOL, "task_id": task_id, "waiter_generation": generation,
        "queue_identity": queue_identity, "dispatch": "pending", "settled": False,
    }


def _record_result(
    queue: TaskQueue, task_id: str, generation: int, before: str,
    state: str, reason: str | None, *, delay: float = 0,
) -> None:
    with queue._connect() as conn:
        ts = queue._now(None)
        conn.execute(
            "UPDATE legacy_waiter_closeouts SET state=?, reason=?, updated_at=?, retry_at=?"
            " WHERE task_id=? AND waiter_generation=? AND state=?",
            (state, reason, ts, ts + delay, task_id, generation, before),
        )


def _observe_attempt(
    queue: TaskQueue, claims: WaiterClaimProvider, task_id: str, generation: int,
    basis: dict[str, Any], owner: ClaimOwner, expected: ClaimEvidence,
    *, check_current: Callable[[], bool],
) -> None:
    try:
        observed = claims.observe(basis["host"], owner, basis["claim_ref"])
    except TaskError:
        observed = None
    if not check_current():
        return
    settled = (
        observed is not None and observed.pins == expected.pins and observed.state == "released"
    )
    _record_result(
        queue, task_id, generation, "attempted", "settled" if settled else "attempted",
        None if settled else "settlement unconfirmed; only the original owner is observed",
        delay=60,
    )


def drain_one(
    queue: TaskQueue, claims: WaiterClaimProvider, *, check_current: Callable[[], bool],
) -> bool:
    """Consume one admission at most once. Never dequeue an uncertain attempt again."""
    with queue._connect() as conn:
        row = conn.execute(
            "SELECT * FROM legacy_waiter_closeouts WHERE state IN ('pending', 'attempted')"
            " AND retry_at<=? ORDER BY retry_at,task_id,waiter_generation LIMIT 1",
            (queue._now(None),),
        ).fetchone()
        if row is not None and json.loads(row["basis"])["queue_identity"] != _queue_identity(conn):
            raise TaskError("closeout belongs to a different queue")
    if row is None or not check_current():
        return False
    task_id, generation = row["task_id"], row["waiter_generation"]
    basis = json.loads(row["basis"])
    owner = ClaimOwner.parse(basis["owner_ref"])
    expected = ClaimEvidence(**basis.pop("claim"))
    if row["state"] == "attempted":
        _observe_attempt(
            queue, claims, task_id, generation, basis, owner, expected,
            check_current=check_current,
        )
        return True
    try:
        original = OriginalWaiterClaim.model_validate(basis.get("original_receipt"))
        if original.pins != expected.pins:
            raise ValueError("receipt and expected claim disagree")
    except ValueError:
        _record_result(queue, task_id, generation, "pending", "blocked",
                       "retained original launch receipt is missing or unqualified")
        return True
    try:
        evidence = claims.observe(basis["host"], owner, basis["claim_ref"])
        if evidence != expected:
            raise TaskError("original owner's held claim changed before cleanup")
        if not check_current():
            return False
        with queue._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if _snapshot(queue, conn, task_id, generation, owner, original) != basis:
                raise TaskError("task or waiter evidence changed before cleanup")
            cur = conn.execute(
                "UPDATE legacy_waiter_closeouts SET state='attempted', updated_at=?, retry_at=?"
                " WHERE task_id=? AND waiter_generation=? AND state='pending'",
                (queue._now(None), queue._now(None) + 60, task_id, generation),
            )
            if not cur.rowcount:
                return False
    except ClaimOwnerUnavailable:
        _record_result(queue, task_id, generation, "pending", "pending",
                       "original workspace owner is temporarily unavailable", delay=60)
        return True
    except TaskError as exc:
        _record_result(queue, task_id, generation, "pending", "blocked", str(exc))
        return True
    if not check_current():
        # This invocation knows it has not issued a Worktrees write.
        _record_result(queue, task_id, generation, "attempted", "pending",
                       "coordinator authority changed before claim settlement")
        return True
    try:
        claims.settle(basis["host"], owner, basis["claim_ref"], expected)
    except TaskError:
        # A timeout or refusal is never permission to write again. Read the
        # exact owner's disposition even if its acknowledgement was lost.
        pass
    _observe_attempt(
        queue, claims, task_id, generation, basis, owner, expected, check_current=check_current,
    )
    return True
