"""Read-only authority observation during first-writer queue publication."""

from __future__ import annotations

import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from update_driver import RequestSpec, StateError, TrustedRunner, current_authority, enqueue
from update_driver import core
from update_driver.authority import ensure_guard


def test_authority_read_during_initial_publication_keeps_one_read_only_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "queue"
    publishing, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []
    validate = core._validate_db

    def pause_publication(db: sqlite3.Connection) -> None:
        validate(db)
        if db.in_transaction and threading.current_thread() is writer:
            publishing.set()
            assert release.wait(5)

    def submit() -> None:
        try:
            enqueue(
                RequestSpec("manager"),
                runner=TrustedRunner((sys.executable, "-c", "pass"), str(tmp_path)),
                root=root,
            )
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(core, "_validate_db", pause_publication)
    writer = threading.Thread(target=submit)
    writer.start()
    try:
        assert publishing.wait(5)
        before = (root / "queue.sqlite3").read_bytes()
        assert current_authority(root=root).configured is False
        assert (root / "queue.sqlite3").read_bytes() == before
    finally:
        release.set()
        writer.join(10)
    assert not writer.is_alive() and not errors
    assert current_authority(root=root).configured is False


@pytest.mark.parametrize("state", ["guard", "table", "view", "version"])
def test_initialization_observation_refuses_incomplete_or_foreign_state(
    tmp_path: Path, state: str,
) -> None:
    root = tmp_path / "queue"
    root.mkdir()
    with sqlite3.connect(root / "queue.sqlite3") as db:
        if state == "guard":
            ensure_guard(root)
        elif state == "table":
            db.execute("CREATE TABLE unrelated (id INTEGER)")
        elif state == "view":
            db.execute("CREATE VIEW unrelated AS SELECT 1")
        else:
            db.execute("PRAGMA user_version=99")
    with pytest.raises(StateError):
        current_authority(root=root)
