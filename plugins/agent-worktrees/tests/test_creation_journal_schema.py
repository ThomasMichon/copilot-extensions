"""Creation journals tolerate columns added by newer custody writers."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from agent_worktrees import config as cfg, creation_requests
from agent_worktrees import receiving_allocation, receiving_creation_journal
from test_receiving_allocation import receiver as receiver


Receiver = tuple[cfg.Config, receiving_allocation.ReceivingAllocation, Path]


def test_cancel_insert_tolerates_additive_journal_columns(receiver: Receiver) -> None:
    config, admission, records = receiver
    database = records.parent / "workspace-creation.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE creations ("
            "key_digest TEXT PRIMARY KEY, version INTEGER NOT NULL, facts TEXT NOT NULL, "
            "status TEXT NOT NULL, worktree TEXT, owner_pid INTEGER, owner_birth TEXT)"
        )

    receiving_creation_journal.cancel(config, admission)

    assert creation_requests.inspect(config, admission.key) == {
        "facts": {"receiving_allocation": admission.to_fields()},
        "status": "terminal",
        "worktree": {"cancelled": True},
    }
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT owner_pid, owner_birth FROM creations"
        ).fetchone() == (None, None)
