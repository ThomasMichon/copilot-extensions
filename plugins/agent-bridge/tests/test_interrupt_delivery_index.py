"""Bound native interrupt observation work independently of settled history."""

from __future__ import annotations

import pytest

from agent_bridge.compatible_inbox import _interrupt_has_pending_input
from agent_bridge.db import Database
from agent_bridge.live_message_schema import INTERRUPT_INDEX, ensure_schema


@pytest.mark.parametrize("history_size", [100, 10_000])
def test_interrupt_probe_work_is_bounded_after_settled_history_growth(
    tmp_db: Database, history_size: int,
) -> None:
    with tmp_db._runtime_transaction(write=True) as conn:
        conn.execute(f"DROP INDEX {INTERRUPT_INDEX}")
        conn.executemany(
            "INSERT INTO live_messages"
            "(session_id,sender,body,created_at,delivered_at,consumed_at,consumption_tracked) "
            "VALUES (?,?,?,?,?,?,1)",
            [("native-history", "peer", "settled", 1.0, 2.0, 3.0)] * history_size,
        )
        ensure_schema(conn)
    with tmp_db._runtime_transaction(write=False) as conn:
        batches = 0

        def bounded_work() -> int:
            nonlocal batches
            batches += 1
            return int(batches > 20)

        conn.set_progress_handler(bounded_work, 100)
        try:
            assert not _interrupt_has_pending_input(conn, "native-history", 0)
        finally:
            conn.set_progress_handler(None, 0)
