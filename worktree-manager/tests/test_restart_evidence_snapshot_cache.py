"""Unchanged restart evidence is read once, never re-parsed on every observer pass."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import restart_evidence


def _positive() -> restart_evidence.PositiveEvidence:
    return restart_evidence.PositiveEvidence(
        project="example",
        worktree_id="worktree-1",
        worktree_path="/path/to/worktree-1",
        native_session_id="00000000-0000-4000-8000-000000000001",
        native_incarnation="native:original",
        binding_proof="inuse-hold-v1",
        owner_revision=1,
        session_incarnation="mux:1:100",
        mapping_revision=3,
        platform="linux",
        environment_id="example-environment",
        boot_id="boot-one",
        observed_at=100.0,
        observation_sequence=1,
    )


def _count_connects(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []
    original = sqlite3.connect

    def counting(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        calls.append(args)
        connection: sqlite3.Connection = original(*args, **kwargs)
        return connection

    monkeypatch.setattr(sqlite3, "connect", counting)
    return calls


def test_unchanged_journal_snapshot_reuses_rows_without_reopening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = restart_evidence.RecoveryJournal(tmp_path)
    journal.observe(_positive())
    connects = _count_connects(monkeypatch)
    first = journal.snapshot()
    first[0]["last_positive"]["observation_sequence"] = 99
    second = journal.snapshot()
    assert len(connects) == 1
    assert second[0]["last_positive"]["observation_sequence"] == 1
    assert journal.snapshot() == second


def test_snapshot_reuse_ends_on_local_and_external_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = restart_evidence.RecoveryJournal(tmp_path)
    evidence = _positive()
    journal.observe(evidence)
    journal.snapshot()
    other = restart_evidence.RecoveryJournal(tmp_path)
    other.observe(dataclasses.replace(evidence, observation_sequence=2, observed_at=110.0))
    assert journal.snapshot()[0]["last_positive"]["observation_sequence"] == 2
    journal.record_exit(evidence, reason="intentional", detail="operator-stop")
    assert journal.snapshot()[0]["disposition"] == "intentional"
    connects = _count_connects(monkeypatch)
    with sqlite3.connect(journal.path) as conn:
        conn.execute("DELETE FROM journal")
    connects.clear()
    assert journal.snapshot() == []
    assert len(connects) == 1


def test_snapshot_is_not_reused_while_a_sidecar_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = restart_evidence.RecoveryJournal(tmp_path)
    journal.observe(_positive())
    sidecar = journal.path.with_name(journal.path.name + "-journal")
    sidecar.write_bytes(b"")
    connects = _count_connects(monkeypatch)
    journal.snapshot()
    journal.snapshot()
    assert len(connects) == 2
    sidecar.unlink()
    journal.snapshot()
    journal.snapshot()
    assert len(connects) == 3
