"""Admission, ownership, machine-placement, and hold checks for ``core_v2``."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from ..action_controls import action_inhibited
from ..admission_holds import STATE_NAME as HOLDS_STATE_NAME, inhibited as scoped_hold_inhibited, read_holds
from ..identity import canonicalize_remote
from ..install_paths import install_dir
from ..legacy_sqlite_connection import open_legacy_connection
from ..overrides import load_overrides, overridden_off_ids
from ..queue_common import machine_matches
from ..queue_execution_handoff import closed_execution
from ..queue_producer_fences import ProducerFenceMixin
from ..queue_writer_epoch import QueueWriterAccess, WriterEpochRefused
from ..supervisor_pool_allocator import allocation_enabled, instance_allocation_enabled
from .models import TaskRecordV2, build_label_filter_sql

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


def _active_legacy_reservation_predicate(conn: sqlite3.Connection, alias: str = "sr") -> str:
    """Return the SQL predicate for a legacy ``spawn_reservations`` row whose body has not retired."""
    sr_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(spawn_reservations)")}
    pending_rel = (
        f" OR COALESCE({alias}.native_release_pending, 0) != 0"
        if "native_release_pending" in sr_cols
        else ""
    )
    return f"({alias}.state IN {ACTIVE_LEGACY_RESERVATION_STATES_SQL}{pending_rel})"


def no_active_legacy_reservation_sql(conn: sqlite3.Connection, table_alias: str = "tasks") -> str:
    """Return a SQL AND-clause excluding rows with active legacy ``spawn_reservations``."""
    if not has_table(conn, "spawn_reservations"):
        return ""
    pred = _active_legacy_reservation_predicate(conn, "sr")
    return (
        "AND NOT EXISTS ("
        "  SELECT 1 FROM spawn_reservations sr "
        f"  WHERE sr.task_id = {table_alias}.id "
        f"    AND {pred}"
        ") "
    )


def or_active_legacy_reservation_sql(conn: sqlite3.Connection, table_alias: str = "other") -> str:
    """Return a SQL OR-clause matching rows with active legacy ``spawn_reservations``."""
    if not has_table(conn, "spawn_reservations"):
        return ""
    pred = _active_legacy_reservation_predicate(conn, "sr")
    return (
        " OR EXISTS ("
        "  SELECT 1 FROM spawn_reservations sr "
        f"  WHERE sr.task_id = {table_alias}.id "
        f"    AND {pred}"
        ")"
    )


def no_governed_relationship_sql(conn: sqlite3.Connection, table_alias: str = "tasks") -> str:
    """Return a SQL AND-clause excluding tasks guarded by ``task_relationship_execution_guard_v6``."""
    parts: list[str] = []
    if has_table(conn, "task_events"):
        te_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(task_events)")}
        if "task_relationship" in te_cols:
            parts.append(
                "AND NOT EXISTS ("
                "  SELECT 1 FROM task_events te "
                f"  WHERE te.task_id = {table_alias}.id AND te.task_relationship IS NOT NULL"
                ") "
            )
    if has_table(conn, "spawn_reservations"):
        sr_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(spawn_reservations)")}
        if "task_relationship_required" in sr_cols:
            parts.append(
                "AND NOT EXISTS ("
                "  SELECT 1 FROM spawn_reservations sr "
                f"  WHERE sr.task_id = {table_alias}.id AND sr.task_relationship_required = 1"
                ") "
            )
    return "".join(parts)


def _ensure_pre_marker_v2_migrated(path: Path, writer_epoch: QueueWriterAccess | None = None) -> None:
    """Upgrade a pre-marker V2 DB so ``core_v2_managed`` is backfilled before engine selection."""
    from ..queue_writer_epoch import require_unenrolled_queue

    if writer_epoch is None:
        require_unenrolled_queue(path)
    if not path.exists():
        return
    stack = ExitStack()
    try:
        conn = _admission_connection(path, writer_epoch, stack)
        conn.row_factory = sqlite3.Row
        if not has_table(conn, "tasks"):
            return
        task_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")}
        if "lease_until" in task_cols and "core_v2_managed" not in task_cols:
            from .schema import migrate_core_v2_schema

            migrate_core_v2_schema(conn)
    except sqlite3.Error:
        if writer_epoch is not None:
            raise WriterEpochRefused("supervisor V2 ownership backfill is unconfirmed") from None
        return
    finally:
        stack.close()


def _admission_connection(
    path: Path, writer_epoch: QueueWriterAccess | None, stack: ExitStack,
) -> sqlite3.Connection:
    if writer_epoch is None:
        return stack.enter_context(closing(open_legacy_connection(path)))
    if writer_epoch.database != path.absolute():
        raise WriterEpochRefused("supervisor admission does not match the selected writer epoch")
    from ..epoch_task_queue import epoch_store_checkout

    return stack.enter_context(epoch_store_checkout(writer_epoch, timeout=5.0))


def has_retained_v2_work(
    db_path: Path | str,
    *,
    repo: str | None = None,
    labels: Sequence[str] | None = None,
    reject_labels: Sequence[str] | None = None,
    owner: str | None = None,
    machine: str | None = None,
) -> bool:
    """Return ``True`` when ``db_path`` has any retained V2 task, attachment, or cleanup in scope."""
    path = Path(db_path)
    if not path.exists():
        return False
    _ensure_pre_marker_v2_migrated(path)
    conn = open_legacy_connection(path)
    conn.row_factory = sqlite3.Row
    try:
        if not has_table(conn, "tasks"):
            return False
        task_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")}
        if "core_v2_managed" not in task_cols:
            return False
        eff_owner = owner if (owner and has_table(conn, "task_events")) else None
        eligible_label_sql, eligible_label_params = build_label_filter_sql(
            labels, reject_labels=reject_labels, allow_owner=None, table_alias="tasks"
        )
        has_tm = "target_machine" in task_cols
        tm_col = ", target_machine" if has_tm else ""
        rows = conn.execute(
            f"SELECT id{tm_col} FROM tasks "  # noqa: S608
            "WHERE core_v2_managed = 1 "
            "AND status IN ('queued', 'claimed', 'started', 'suspended', 'submitted') "
            "AND (? IS NULL OR repo = ?) "
            f"{eligible_label_sql}",
            (repo, repo, *eligible_label_params),
        ).fetchall()
        for row in rows:
            if not has_tm or row_machine_matches(row["target_machine"], machine):
                return True
        if eff_owner and reject_labels:
            owner_label_sql, owner_label_params = build_label_filter_sql(
                labels, reject_labels=reject_labels, allow_owner=eff_owner, table_alias="tasks"
            )
            pending_sql = (
                " OR (status = 'queued' AND (pending_dedup_key IS NOT NULL OR pending_worktree_id IS NOT NULL))"
                if ("pending_dedup_key" in task_cols and "pending_worktree_id" in task_cols)
                else ""
            )
            owner_rows = conn.execute(
                f"SELECT id{tm_col} FROM tasks "  # noqa: S608
                "WHERE core_v2_managed = 1 "
                f"AND (status IN ('claimed', 'started', 'suspended', 'submitted'){pending_sql}) "
                "AND (? IS NULL OR repo = ?) "
                f"{owner_label_sql}",
                (repo, repo, *owner_label_params),
            ).fetchall()
            for row in owner_rows:
                if not has_tm or row_machine_matches(row["target_machine"], machine):
                    return True
        if has_table(conn, "task_attachments"):
            att_label_sql, att_label_params = build_label_filter_sql(
                labels,
                reject_labels=reject_labels,
                allow_owner=eff_owner,
                table_alias="t",
                require_task_row=True,
            )
            att_rows = conn.execute(
                f"SELECT t.target_machine AS target_machine FROM task_attachments a "  # noqa: S608
                "JOIN tasks t ON t.id = a.task_id "
                "WHERE a.detached_at IS NULL AND t.core_v2_managed = 1 "
                "AND (? IS NULL OR t.repo = ?) "
                f"{att_label_sql}",
                (repo, repo, *att_label_params),
            ).fetchall()
            for arow in att_rows:
                if not has_tm or row_machine_matches(arow["target_machine"], machine):
                    return True
        cleanup_label_sql, cleanup_label_params = build_label_filter_sql(
            labels,
            reject_labels=reject_labels,
            allow_owner=eff_owner,
            table_alias="t",
            require_task_row=bool(labels),
        )
        for tbl in ("v2_session_cleanups", "v2_workspace_cleanups", "v2_workspace_key_cleanups"):
            if has_table(conn, tbl):
                c_row = conn.execute(
                    f"SELECT 1 FROM {tbl} c "  # noqa: S608
                    "LEFT JOIN tasks t ON t.id = c.task_id "
                    "WHERE (? IS NULL OR COALESCE(t.repo, c.repo) IS NULL OR COALESCE(t.repo, c.repo) = ?) "
                    f"{cleanup_label_sql} LIMIT 1",
                    (repo, repo, *cleanup_label_params),
                ).fetchone()
                if c_row is not None:
                    return True
        return False
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def normalized_machine_pin(raw: object) -> str | None:
    """Normalize a stored ``target_machine`` value (treating blank strings as unpinned)."""
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    return stripped or None


def _attachment_handoff_session_ids(
    conn: sqlite3.Connection,
    task_id: str,
    bridge_session_id: str,
    *,
    attachment_id: int | None = None,
) -> set[str]:
    """Return ``bridge_session_id`` plus all contiguous ``handoff_successor`` predecessor sessions."""
    session_ids: set[str] = {bridge_session_id} if bridge_session_id else set()
    if not has_table(conn, "task_attachments"):
        return session_ids
    att_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(task_attachments)")}
    if "bridge_session_id" not in att_cols or "detach_reason" not in att_cols:
        return session_ids
    rows = conn.execute(
        "SELECT id, bridge_session_id, detach_reason FROM task_attachments "
        "WHERE task_id = ? ORDER BY id DESC",
        (task_id,),
    ).fetchall()
    start_idx: int | None = None
    for idx, row in enumerate(rows):
        if attachment_id is not None:
            if int(row["id"]) == attachment_id:
                start_idx = idx
                break
        elif str(row["bridge_session_id"] or "") == bridge_session_id:
            start_idx = idx
            break
    if start_idx is None:
        return session_ids
    cur_sid = str(rows[start_idx]["bridge_session_id"] or "")
    if cur_sid:
        session_ids.add(cur_sid)
    for prev in rows[start_idx + 1 :]:
        if str(prev["detach_reason"] or "") != "handoff_successor":
            break
        prev_sid = str(prev["bridge_session_id"] or "")
        if prev_sid:
            session_ids.add(prev_sid)
    return session_ids


def has_retained_rejection_for_session(
    conn: sqlite3.Connection,
    task_id: str,
    bridge_session_id: str,
    *,
    attachment_id: int | None = None,
) -> bool:
    """Return ``True`` when ``task_id`` has an evaluator rejection bound to ``bridge_session_id`` or its handoff lineage."""
    if not bridge_session_id or not has_table(conn, "task_steer"):
        return False
    lineage_sids = _attachment_handoff_session_ids(
        conn, task_id, bridge_session_id, attachment_id=attachment_id
    )
    if not lineage_sids:
        return False
    rows = conn.execute(
        "SELECT fields FROM task_steer "
        "WHERE task_id = ? AND sender = 'evaluator' "
        "ORDER BY id DESC",
        (task_id,),
    ).fetchall()
    for row in rows:
        raw = row["fields"]
        if not isinstance(raw, str) or "verification_rejection" not in raw:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue
        rej = parsed.get("verification_rejection")
        if not isinstance(rej, dict):
            continue
        sub = rej.get("submission")
        if isinstance(sub, dict) and str(sub.get("owner_session_id") or "") in lineage_sids:
            return True
    return False


def row_machine_matches(raw_target_machine: object, machine: str | None) -> bool:
    """Apply canonical case-insensitive ``machine_matches`` semantics to a task row."""
    return machine_matches(normalized_machine_pin(raw_target_machine), machine)


def _cohort_revision_active_conn(conn: sqlite3.Connection) -> bool:
    if has_table(conn, "pool_catalog_clock"):
        clock_row = conn.execute(
            "SELECT cohort_revision FROM pool_catalog_clock WHERE singleton = 1"
        ).fetchone()
        if (
            clock_row is not None
            and clock_row["cohort_revision"] is not None
            and int(clock_row["cohort_revision"]) > 0
        ):
            return True
    if has_table(conn, "pool_catalog_cohort_history"):
        hist_row = conn.execute(
            "SELECT MAX(revision) AS rev FROM pool_catalog_cohort_history"
        ).fetchone()
        if hist_row is not None and hist_row["rev"] is not None and int(hist_row["rev"]) > 0:
            return True
    return False


def _canonical_selector_set(raw: object) -> set[str]:
    if not raw:
        return set()
    items: list[object]
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text == "[]":
            return set()
        try:
            parsed = json.loads(text)
        except ValueError:
            return set()
        if not isinstance(parsed, list):
            return set()
        items = parsed
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return set()
    result: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        token = item.strip()
        if token.startswith("repo:"):
            canon = canonicalize_remote(token.removeprefix("repo:"))
            result.add(f"repo:{canon}" if canon else token)
        elif token.startswith("machine:"):
            result.add(f"machine:{token.removeprefix('machine:').strip().lower()}")
        else:
            result.add(token)
    return result


def task_row_claim_rejected(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    machine: str | None = None,
    repo: str | None = None,
    task_filter: Callable[[sqlite3.Row], bool] | None = None,
    cohort_active: bool | None = None,
) -> bool:
    """Return ``True`` when ``row`` must NOT be claimed under the active transaction."""
    keys = set(row.keys())
    if "target_machine" in keys and not row_machine_matches(row["target_machine"], machine):
        return True
    if "requires" in keys or "excludes" in keys:
        full_caps: set[str] = set()
        if machine and machine.strip():
            full_caps.add(f"machine:{machine.strip().lower()}")
        eff_repo = repo or (str(row["repo"]) if "repo" in keys and row["repo"] else None)
        if eff_repo:
            canon_repo = canonicalize_remote(eff_repo)
            if canon_repo:
                full_caps.add(f"repo:{canon_repo}")
        if "requires" in keys:
            req_tokens = _canonical_selector_set(row["requires"])
            if req_tokens and not req_tokens.issubset(full_caps):
                return True
        if "excludes" in keys:
            exc_tokens = _canonical_selector_set(row["excludes"])
            if exc_tokens and (exc_tokens & full_caps):
                return True
    task_id = str(row["id"])
    source = str(row["source"]) if "source" in keys and row["source"] is not None else None
    if source == "ci-repair":
        return True
    if (
        has_table(conn, "task_pool_assignments")
        and conn.execute(
            "SELECT 1 FROM task_pool_assignments WHERE task_id = ? LIMIT 1",
            (task_id,),
        ).fetchone()
        is not None
    ):
        return True
    is_cohort_active = _cohort_revision_active_conn(conn) if cohort_active is None else cohort_active
    if is_cohort_active:
        has_v2_att = (
            conn.execute(
                "SELECT 1 FROM task_attachments "
                "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                (task_id,),
            ).fetchone()
            is not None
        )
        if not has_v2_att:
            return True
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


def _extract_target(task_or_row: TaskRecordV2 | sqlite3.Row) -> str | None:
    if isinstance(task_or_row, TaskRecordV2):
        raw: object = task_or_row.target
    elif "target" in task_or_row.keys():
        raw = task_or_row["target"]
    else:
        return None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def make_lane_paused_predicate(
    supervisor_id: str,
    *,
    override_file: Path,
    agents: Sequence[str] = (),
    instance: tuple[str, str, str] | None = None,
) -> Callable[[], bool]:
    """Return a live predicate honoring overrides, global ``worker-admission``, and lane/instance holds."""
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
        if (
            instance is not None
            and os.environ.get("AGENT_DISPATCH_POOL_ALLOCATION") is not None
            and not instance_allocation_enabled(instance, broad_enabled=allocation_enabled())
        ):
            return True
        if scoped_hold_inhibited(
            pool=supervisor_id,
            instance=instance,
            labels=(),
            kind="finite",
            agents=agent_tuple,
        ):
            return True
        return False

    return _is_paused


class _TaskAdmissionFilter:
    """Per-task admission filter supporting once-per-pass policy snapshots outside SQLite locks."""

    def __init__(
        self,
        supervisor_id: str,
        *,
        agents: Sequence[str] = (),
        instance: tuple[str, str, str] | None = None,
    ) -> None:
        self._supervisor_id = supervisor_id
        self._agents = tuple(dict.fromkeys(a for a in agents if a))
        self._instance = instance

    def snapshot(self) -> Callable[[Any], bool]:
        """Capture global inhibition, pool allocation, and holds ONCE in memory before BEGIN IMMEDIATE."""
        if action_inhibited("worker-admission", logger=log):
            return lambda _task_or_row: False
        if (
            self._instance is not None
            and os.environ.get("AGENT_DISPATCH_POOL_ALLOCATION") is not None
            and not instance_allocation_enabled(
                self._instance, broad_enabled=allocation_enabled()
            )
        ):
            return lambda _task_or_row: False
        try:
            holds = frozenset(read_holds(install_dir() / HOLDS_STATE_NAME))
        except (OSError, ValueError, RecursionError, TypeError):
            log.warning("invalid worker admission holds; refusing new admission")
            return lambda _task_or_row: False
        if not holds:
            return lambda _task_or_row: True
        sup_id = self._supervisor_id
        inst = self._instance
        agent_tuple = self._agents

        def _check_cached(task_or_row: Any) -> bool:
            task_target = _extract_target(task_or_row)
            eff_agents = (
                tuple(dict.fromkeys((*agent_tuple, task_target)))
                if task_target and task_target not in agent_tuple
                else agent_tuple
            )
            return not scoped_hold_inhibited(
                pool=sup_id,
                instance=inst,
                labels=_extract_labels(task_or_row),
                kind=_extract_kind(task_or_row),
                agents=eff_agents,
                holds=holds,
            )

        return _check_cached

    def __call__(self, task_or_row: Any) -> bool:
        return self.snapshot()(task_or_row)


def make_task_admission_filter(
    supervisor_id: str,
    *,
    agents: Sequence[str] = (),
    instance: tuple[str, str, str] | None = None,
) -> Callable[[Any], bool]:
    """Return a per-task predicate enforcing global ``worker-admission`` and scoped label/agent/instance holds."""
    return _TaskAdmissionFilter(supervisor_id, agents=agents, instance=instance)


def has_configured_pool_cohort(
    db_path: Path | str, *, writer_epoch: QueueWriterAccess | None = None,
) -> bool:
    """Return ``True`` when ``db_path`` has a published configured pool cohort requiring allocator custody."""
    path = Path(db_path)
    if not path.exists():
        return False
    stack = ExitStack()
    try:
        conn = _admission_connection(path, writer_epoch, stack)
        conn.row_factory = sqlite3.Row
        if has_table(conn, "pool_catalog_clock"):
            clock_row = conn.execute(
                "SELECT cohort_revision FROM pool_catalog_clock WHERE singleton = 1"
            ).fetchone()
            if (
                clock_row is not None
                and clock_row["cohort_revision"] is not None
                and int(clock_row["cohort_revision"]) > 0
            ):
                return True
        if has_table(conn, "pool_catalog_cohort_history"):
            row = conn.execute(
                "SELECT MAX(revision) AS rev FROM pool_catalog_cohort_history"
            ).fetchone()
            if row is not None and row["rev"] is not None and int(row["rev"]) > 0:
                return True
        return False
    except sqlite3.Error:
        if writer_epoch is not None:
            raise WriterEpochRefused("supervisor pool-cohort admission is unconfirmed") from None
        return False
    finally:
        stack.close()


def has_retained_legacy_work(
    db_path: Path | str,
    *,
    repo: str | None = None,
    labels: Sequence[str] | None = None,
    machine: str | None = None,
    writer_epoch: QueueWriterAccess | None = None,
) -> bool:
    """Return ``True`` when ``db_path`` holds retained legacy-owned work in this lane's scope."""
    path = Path(db_path)
    if not path.exists():
        return False
    _ensure_pre_marker_v2_migrated(path, writer_epoch)
    stack = ExitStack()
    try:
        conn = _admission_connection(path, writer_epoch, stack)
        conn.row_factory = sqlite3.Row
        if not has_table(conn, "tasks"):
            return False
        task_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")}
        if "status" not in task_cols:
            return False
        has_v2_col = "core_v2_managed" in task_cols
        has_target_machine = "target_machine" in task_cols
        has_att = has_table(conn, "task_attachments")
        has_res = has_table(conn, "spawn_reservations")

        v2_clause = "COALESCE(tasks.core_v2_managed, 0) = 0" if has_v2_col else "1 = 1"
        label_sql, label_params = (
            build_label_filter_sql(labels, table_alias="tasks")
            if "labels" in task_cols
            else ("", ())
        )
        repo_sql = "AND (? IS NULL OR tasks.repo = ?) " if "repo" in task_cols else ""
        repo_params: tuple[object, ...] = (repo, repo) if "repo" in task_cols else ()

        legacy_signals = ["tasks.status IN ('claimed', 'started', 'suspended')"]
        if has_att:
            legacy_signals.append(
                "EXISTS (SELECT 1 FROM task_attachments a "
                "WHERE a.task_id = tasks.id AND a.detached_at IS NULL)"
            )
        if has_res:
            sr_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(spawn_reservations)")}
            pending_rel = (
                " OR COALESCE(sr.native_release_pending, 0) != 0"
                if "native_release_pending" in sr_cols
                else ""
            )
            legacy_signals.append(
                "EXISTS (SELECT 1 FROM spawn_reservations sr "
                "WHERE sr.task_id = tasks.id "
                f"AND (sr.state IN {ACTIVE_LEGACY_RESERVATION_STATES_SQL}{pending_rel}))"
            )
            if "task_relationship_required" in sr_cols:
                legacy_signals.append(
                    "(tasks.status = 'queued' AND EXISTS (SELECT 1 FROM spawn_reservations sr "
                    "WHERE sr.task_id = tasks.id AND sr.task_relationship_required = 1))"
                )
        if has_table(conn, "task_events"):
            te_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(task_events)")}
            if "task_relationship" in te_cols:
                legacy_signals.append(
                    "(tasks.status = 'queued' AND EXISTS (SELECT 1 FROM task_events te "
                    "WHERE te.task_id = tasks.id AND te.task_relationship IS NOT NULL))"
                )
        select_tm = "tasks.target_machine" if has_target_machine else "NULL AS target_machine"
        rows = conn.execute(
            f"SELECT tasks.id, {select_tm} FROM tasks "  # noqa: S608
            f"WHERE ({v2_clause}) "
            f"AND ({' OR '.join(legacy_signals)}) "
            f"{repo_sql}"
            f"{label_sql}",
            (*repo_params, *label_params),
        ).fetchall()
        return any(row_machine_matches(r["target_machine"], machine) for r in rows)
    except sqlite3.Error:
        if writer_epoch is not None:
            raise WriterEpochRefused("supervisor retained-work admission is unconfirmed") from None
        return False
    finally:
        stack.close()
