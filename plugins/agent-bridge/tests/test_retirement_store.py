"""Verify retirement preflight against the predecessor's store, not incoming config."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from zdd import process_exit, routing

from agent_bridge.db import Database
from agent_bridge.retirement_store import (
    STORE_UNCONFIRMED,
    bind_retirement_store,
    conditional_retirement_admission,
    same_retirement_store,
)
from agent_bridge.routing_state import RetirementPublicationRouting


def test_publication_refuses_an_empty_replacement_store_without_changing_the_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = tmp_path / "original" / "bridge.db"
    incoming = tmp_path / "incoming" / "bridge.db"
    incumbent, successor_db = Database(original), Database(incoming)
    try:
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
        bind_retirement_store(incumbent, old.port)
        assert same_retirement_store(original, old)
        assert not same_retirement_store(incoming, old)
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: False)
        table = routing.read_table(tmp_path, strict=True)

        def publish(path: Path) -> None:
            RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
                tmp_path, bind="127.0.0.1", port=40232, pid=os.getpid(), version="new",
                demote_existing=True, expected_active=old,
            )

        with pytest.raises(routing.ActivePublicationRefused, match=STORE_UNCONFIRMED):
            publish(incoming)
        assert routing.read_table(tmp_path, strict=True) == table
        publish(original)
        assert (routing.read_table(tmp_path, strict=True) or {})["active"]["version"] == "new"
    finally:
        incumbent.close()
        successor_db.close()


def test_record_is_ineligible_after_operation_store_replacement(tmp_path: Path) -> None:
    from dataclasses import replace

    from agent_bridge.core_v2.operations import OperationStore

    original = tmp_path / "bridge.db"
    with OperationStore(tmp_path / "core_v2.db"):
        db = Database(original)
        try:
            old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
            bind_retirement_store(db, old.port)
            assert same_retirement_store(original, old)
            assert not same_retirement_store(original, replace(old, process_start_time="1"))
        finally:
            db.close()
    (tmp_path / "core_v2.db").rename(tmp_path / "old-core.db")
    with OperationStore(tmp_path / "core_v2.db"):
        assert not same_retirement_store(original, old)


def test_conditional_check_revisits_retirement_at_publication_under_the_writer_slot(tmp_path: Path) -> None:
    import sqlite3
    import time
    from contextlib import closing

    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
        bind_retirement_store(db, old.port)
        with conditional_retirement_admission(db, old) as refuse:
            with closing(sqlite3.connect(path, timeout=0)) as writer:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("BEGIN IMMEDIATE")
            assert refuse() is None
        db.create_session("held", "held", None, str(tmp_path), "local", "idle", time.time())
        assert db.retain_worktree_for_exact_end("held")
        with conditional_retirement_admission(db, old) as refuse:
            assert refuse() == "Exact retirement keeps the current predecessor active"
    finally:
        db.close()
