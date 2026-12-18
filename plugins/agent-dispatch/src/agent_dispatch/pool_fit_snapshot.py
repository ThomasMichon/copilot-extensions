"""Bounded configuration-fit evidence, not proof of live pool capacity."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, TypedDict

from .admission_holds import STATE_NAME, inhibited, read_holds
from .finite_routing import (
    MAX_ROUTING_METADATA_BYTES,
    finite_available,
    read_routing_task,
    routing_metadata_size,
)
from .install_paths import install_dir
from .queue_pool_placement import _permits
from .queue_records import TaskError
from .task_execution import require_spawn_intent

if TYPE_CHECKING:
    from .queue import TaskQueue

MAX_SCOPES = 32
MAX_METADATA_BYTES = 512 * 1024
MAX_DEFINITIONS = 64
MAX_OPTIONS = 9
MAX_TASK_TYPES = 32
MAX_TASK_TYPE_CHARS = 256


class PoolOption(TypedDict):
    registration: str
    machine: str
    environment: str
    label: str
    task_types: list[str]


class PoolFitSnapshot(TypedDict):
    version: int
    task_id: str
    repo: str
    task_updated_at: float
    task_generation: int
    task_event_id: int
    catalog_revision: int
    capacity_checked: bool
    label: str
    candidates: list[PoolOption]
    unavailable: str | None


def _bounded_catalog_metadata(conn: sqlite3.Connection) -> bool:
    sizes = conn.execute(
        "SELECT length(cast(definitions AS blob)) AS definitions_size, "
        "length(cast(request AS blob)) AS request_size, length(cast(machine AS blob)), "
        "length(cast(env AS blob)), length(cast(publisher_id AS blob)), "
        "length(cast(state AS blob)), length(cast(input_revision AS blob)), "
        "length(cast(reason AS blob)) FROM pool_publication_scopes LIMIT ?",
        (MAX_SCOPES + 1,),
    ).fetchall()
    if len(sizes) > MAX_SCOPES:
        return False
    clock = conn.execute(
        "SELECT length(cast(cohort_observation AS blob)) AS observation_size, "
        "length(cast(cohort_request AS blob)) AS request_size, "
        "length(cast(cohort_last_complete AS blob)) "
        "FROM pool_catalog_clock WHERE singleton = 1",
    ).fetchone()
    return clock is not None and sum(
        int(size or 0) for row in (*sizes, clock) for size in row
    ) <= MAX_METADATA_BYTES


def _read(
    queue: TaskQueue, conn: sqlite3.Connection, task_id: str, repo: str,
) -> PoolFitSnapshot:
    checked_size = routing_metadata_size(conn, task_id)
    if checked_size is None:
        raise TaskError("no finite task in the requested repository lane")
    if checked_size > MAX_ROUTING_METADATA_BYTES:
        raise TaskError("task routing metadata exceeds its preview budget")
    task = read_routing_task(conn, task_id, checked_size=checked_size)
    if task is None or task.repo != repo or task.kind != "finite":
        raise TaskError("no finite task in the requested repository lane")
    result: PoolFitSnapshot = {
        "version": 1, "task_id": task_id, "repo": repo,
        "task_updated_at": task.updated_at, "task_generation": task.generation,
        "task_event_id": 0, "catalog_revision": 0, "capacity_checked": False,
        "label": " ".join(task.title.split())[:120], "candidates": [], "unavailable": None,
    }

    def defer(reason: str) -> PoolFitSnapshot:
        return {**result, "unavailable": reason}

    now = queue._now(None)
    try:
        queue.require_worker_admission()
        holds = frozenset(read_holds(install_dir() / STATE_NAME))
        if any(json.loads(key)[0] == "agent" for key in holds):
            return defer("agent_hold_unqualified")
        if task.origin_ref is not None:
            return defer("task_not_available")
        if not finite_available(queue, conn, task, now, holds=holds):
            return defer("task_not_available")
        require_spawn_intent(conn, task)
    except TaskError:
        return defer("task_not_available")
    event_id = conn.execute(
        "SELECT max(id) FROM task_events WHERE task_id = ?", (task.id,),
    ).fetchone()[0]
    if (
        type(event_id) is not int or event_id < 1 or task.generation < 0
        or not math.isfinite(task.updated_at) or task.updated_at <= 0
    ):
        return defer("task_revision_unavailable")
    result["task_event_id"] = event_id
    if not _bounded_catalog_metadata(conn):
        return defer("catalog_scope_too_large")
    catalog = queue._pool_catalog_from_conn(conn, now=now)
    if not (catalog.ready and catalog.configured_ready) or catalog.revision < 1:
        return defer("catalog_not_ready")
    result["catalog_revision"] = catalog.revision
    if len(catalog.definitions) > MAX_DEFINITIONS:
        return defer("catalog_scope_too_large")
    candidates: list[PoolOption] = []
    for definition in catalog.definitions:
        if inhibited(
            pool=None, instance=definition.identity, labels=task.labels, kind=task.kind,
            agents=(), holds=holds,
        ) or not _permits(definition, task):
            continue
        task_types = sorted(definition.filters.permit.get("task-type", ()))
        if len(task_types) > MAX_TASK_TYPES or any(
            not 1 <= len(value) <= MAX_TASK_TYPE_CHARS or not value.isprintable()
            for value in task_types
        ):
            return defer("pool_task_type_scope_too_large")
        candidates.append({
            "registration": definition.registration_id, "machine": definition.machine,
            "environment": definition.env,
            "label": " ".join(definition.registration_id.split())[:120],
            "task_types": task_types,
        })
        if len(candidates) > MAX_OPTIONS:
            return defer("candidate_set_too_large")
    if not candidates:
        return defer("no_compatible_pool")
    return {**result, "candidates": candidates}


def read_pool_fit(queue: TaskQueue, task_id: str, repo: str) -> PoolFitSnapshot:
    lane = queue._canonical_repo(repo)
    if not lane:
        raise TaskError("pool fit requires an explicit repository lane")
    ticks = 0

    def budget() -> int:
        nonlocal ticks
        ticks += 1
        return int(ticks > 100)

    try:
        connection = queue._open_connection(factory=sqlite3.Connection, configure_wal=False)
        with closing(connection) as conn:
            conn.execute("PRAGMA busy_timeout=250")
            conn.set_progress_handler(budget, 1000)
            conn.execute("BEGIN")
            return _read(queue, conn, task_id, lane)
    except (sqlite3.OperationalError, OSError, ValueError, TypeError, RecursionError) as exc:
        raise TaskError("bounded pool fit evidence is unavailable") from exc
