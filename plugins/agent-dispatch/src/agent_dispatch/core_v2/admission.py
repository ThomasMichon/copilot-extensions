"""Admission, ownership, machine-placement, and hold checks for ``core_v2``."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..action_controls import action_inhibited
from ..admission_holds import inhibited as scoped_hold_inhibited
from ..overrides import load_overrides, overridden_off_ids
from ..queue_common import machine_matches
from ..queue_execution_handoff import closed_execution
from ..queue_producer_fences import ProducerFenceMixin
from .models import TaskRecordV2

log = logging.getLogger("agent-dispatch.core-v2.admission")

ACTIVE_LEGACY_RESERVATION_STATES_SQL = "('reserving', 'spawned', 'cold', 'releasing')"


def has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return whether ``table_name`` exists in ``conn``."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table_name,),
        ).fetchone()
        is not None
    )


def no_active_legacy_reservation_sql(conn: sqlite3.Connection, table_alias: str = "tasks") -> str:
    """Return a SQL AND-clause excluding rows with active legacy ``spawn_reservations``."""
    if not has_table(conn, "spawn_reservations"):
        return ""
    return (
        "AND NOT EXISTS ("
        "  SELECT 1 FROM spawn_reservations sr "
        f"  WHERE sr.task_id = {table_alias}.id "
        f"    AND sr.state IN {ACTIVE_LEGACY_RESERVATION_STATES_SQL}"
        ") "
    )


def normalized_machine_pin(raw: object) -> str | None:
    """Normalize a stored ``target_machine`` value (treating blank strings as unpinned)."""
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    return stripped or None


def row_machine_matches(raw_target_machine: object, machine: str | None) -> bool:
    """Apply canonical case-insensitive ``machine_matches`` semantics to a task row."""
    return machine_matches(normalized_machine_pin(raw_target_machine), machine)


def task_row_claim_rejected(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    machine: str | None = None,
    task_filter: Callable[[sqlite3.Row], bool] | None = None,
) -> bool:
    """Return ``True`` when ``row`` must NOT be claimed under the active transaction."""
    keys = set(row.keys())
    if "target_machine" in keys and not row_machine_matches(row["target_machine"], machine):
        return True
    task_id = str(row["id"])
    if has_table(conn, "execution_admission_closures") and closed_execution(conn, task_id) is not None:
        return True
    if (
        has_table(conn, "producer_scopes")
        and "producer_fence" in keys
        and "producer_request_hash" in keys
        and ProducerFenceMixin._claim_fence_rejection(conn, row) is not None
    ):
        return True
    if task_filter is not None and not task_filter(row):
        return True
    return False


def _extract_labels(task_or_row: TaskRecordV2 | sqlite3.Row) -> tuple[str, ...]:
    if isinstance(task_or_row, TaskRecordV2):
        return task_or_row.labels
    raw = task_or_row["labels"] if "labels" in task_or_row.keys() else None
    if not raw:
        return ()
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed if isinstance(item, str) and item)


def _extract_kind(task_or_row: TaskRecordV2 | sqlite3.Row) -> str:
    if isinstance(task_or_row, TaskRecordV2):
        return "finite"
    if "kind" in task_or_row.keys():
        raw = task_or_row["kind"]
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return "finite"


def make_lane_paused_predicate(
    supervisor_id: str,
    *,
    override_file: Path,
    agents: Sequence[str] = (),
) -> Callable[[], bool]:
    """Return a live predicate honoring overrides, global ``worker-admission``, and lane holds."""
    agent_tuple = tuple(dict.fromkeys(a for a in agents if a))

    def _is_paused() -> bool:
        try:
            overrides = load_overrides(override_file)
            if supervisor_id in overridden_off_ids(overrides):
                return True
        except Exception:
            pass
        if action_inhibited("worker-admission", logger=log):
            return True
        if scoped_hold_inhibited(
            pool=supervisor_id,
            instance=None,
            labels=(),
            kind="finite",
            agents=agent_tuple,
        ):
            return True
        return False

    return _is_paused


def make_task_admission_filter(
    supervisor_id: str,
    *,
    agents: Sequence[str] = (),
) -> Callable[[Any], bool]:
    """Return a per-task predicate enforcing global ``worker-admission`` and scoped label/agent holds."""
    agent_tuple = tuple(dict.fromkeys(a for a in agents if a))

    def _can_admit(task_or_row: Any) -> bool:
        if action_inhibited("worker-admission", logger=log):
            return False
        labels = _extract_labels(task_or_row)
        kind = _extract_kind(task_or_row)
        return not scoped_hold_inhibited(
            pool=supervisor_id,
            instance=None,
            labels=labels,
            kind=kind,
            agents=agent_tuple,
        )

    return _can_admit
