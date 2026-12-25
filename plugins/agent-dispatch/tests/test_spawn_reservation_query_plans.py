"""Supervisor reservation polls use selective indexes instead of reading all history."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_execution_wakes import ReservationWakeSnapshot
from agent_dispatch.queue_pool_accountability import ReservationAccountability
from agent_dispatch.queue_records import SpawnState


def _traced(conn: sqlite3.Connection, action: Callable[[], object]) -> list[str]:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        action()
    finally:
        conn.set_trace_callback(None)
    return statements


def _plans(conn: sqlite3.Connection, statements: list[str], needle: str) -> list[list[str]]:
    matched = [statement for statement in statements if needle in statement]
    assert matched, statements
    return [
        [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
        for statement in matched
    ]


def test_reservation_release_and_conclusion_polls_use_selective_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    statements: list[str] = []
    original = queue._connect

    def traced_connect() -> sqlite3.Connection:
        conn = original()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(queue, "_connect", traced_connect)
    queue.list_reservations(
        state=[SpawnState.FAILED, SpawnState.SETTLED, SpawnState.DEFERRED, SpawnState.REARMED],
        native_release_pending=True,
    )
    queue.list_reservations(
        state=[SpawnState.FAILED, SpawnState.SETTLED], conclusion_state="pending",
    )
    monkeypatch.undo()
    with queue._connect() as conn:
        release, conclusion = _plans(conn, statements, "FROM spawn_reservations r")
    assert any("idx_spawn_res_native_release_pending" in detail for detail in release), release
    assert any("idx_spawn_res_conclusion" in detail for detail in conclusion), conclusion


def test_pool_accountability_reads_history_from_covering_indexes(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    with queue._connect() as conn:
        statements = _traced(conn, lambda: ReservationAccountability(conn))
        (creations,) = _plans(conn, statements, "MIN(creation_key)")
        assert any(
            "COVERING INDEX idx_spawn_res_task_creation" in detail for detail in creations
        ), creations
        statements = _traced(conn, lambda: ReservationWakeSnapshot(conn))
        for plan in _plans(conn, statements, "execution_send_state IN"):
            assert any("_execution_send_state (execution_send_state=?)" in d for d in plan), plan
            assert not any(detail.startswith("SCAN") for detail in plan), plan
