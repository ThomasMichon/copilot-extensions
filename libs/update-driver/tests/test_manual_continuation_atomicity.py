"""Atomicity and non-completed row validation tests for bounded manual continuation."""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from single_instance_lease.operation import OperationLock

from update_driver import (
    RequestSpec,
    StateError,
    TrustedRunner,
    boot,
    change_authority,
    core,
    drain,
    enqueue,
    foundation_state,
    foundation_status,
    run_explicit,
    status,
)
from update_driver import _continuation as continuation
from update_driver._directory import create_queue_directory

BOOT = "linux:11111111-1111-4111-8111-111111111111"
DIGEST = "a" * 64


@pytest.fixture
def area(tmp_path: Path) -> Path:
    return tmp_path.resolve()


def _runner(area: Path) -> TrustedRunner:
    return TrustedRunner((sys.executable, "-c", "pass"), str(area))


def _record(executed: list[str], tx: core.Transaction) -> int:
    executed.append(tx.request.id)
    return 0


@pytest.mark.parametrize("foundation_mode", ["running", "interrupted"])
def test_invalid_retained_uncertain_file_rejects_before_mutating_foundation(
    area: Path, monkeypatch: pytest.MonkeyPatch, foundation_mode: str,
) -> None:
    root = area / "bad-retained"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        op = foundation_state.begin(root, DIGEST, owned)
        if foundation_mode == "interrupted":
            foundation_state.finish(root, op, owned, exit_code=None, error="owner_lost_custody")
    before = (root / foundation_state.FILENAME).read_bytes()
    (root / continuation.RETAINED_DIRECTORY).write_text("not a directory", encoding="utf-8")

    with pytest.raises(StateError, match="retained uncertain state directory"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / foundation_state.FILENAME).read_bytes() == before
    current = foundation_status(root=root)
    assert current is not None and current.state == foundation_mode and current.fenced


@pytest.mark.parametrize("foundation_mode", ["running", "interrupted"])
@pytest.mark.parametrize("corruption", ["corrupt_header", "malformed_pending_row"])
def test_guarded_corrupt_queue_rejects_before_mutating_foundation(
    area: Path, monkeypatch: pytest.MonkeyPatch, foundation_mode: str, corruption: str,
) -> None:
    root = area / "guarded-corrupt"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    change_authority(
        "project", project="demo", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    prior = enqueue(
        RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
        runner=_runner(area), root=root,
    )
    with OperationLock(root / "execution.lock") as owned:
        op = foundation_state.begin(root, DIGEST, owned)
        if foundation_mode == "interrupted":
            foundation_state.finish(root, op, owned, exit_code=None, error="owner_lost_custody")
    foundation_before = (root / foundation_state.FILENAME).read_bytes()

    if corruption == "corrupt_header":
        (root / "queue.sqlite3").write_bytes(b"corrupt guarded bytes")
    else:
        with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
            db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))

    with pytest.raises(core.UnrecoverableQueueError):
        enqueue(
            RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    current = foundation_status(root=root)
    assert current is not None and current.state == foundation_mode and current.fenced
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


@pytest.mark.parametrize("mode", ["enqueue", "run_explicit"])
def test_malformed_never_started_pending_row_in_unguarded_queue_is_retained_before_admission(
    area: Path, mode: str,
) -> None:
    root = area / "unguarded-malformed-pending"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
    corrupt_bytes = (root / "queue.sqlite3").read_bytes()

    executed: list[str] = []
    if mode == "enqueue":
        admitted = enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
        assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
        assert executed == [admitted.id]
        assert status(admitted.id, root=root).state == "completed"
    else:
        result = run_explicit(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
            executor=lambda tx: _record(executed, tx),
        )
        assert executed == [result.id]
        assert result.state == "completed" and result.exit_code == 0

    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    assert (retained[0] / "queue.sqlite3").read_bytes() == corrupt_bytes


def test_malformed_never_started_pending_row_fails_closed_while_execution_lock_held(
    area: Path,
) -> None:
    root = area / "live-malformed-pending"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
    before = (root / "queue.sqlite3").read_bytes()

    with OperationLock(root / "execution.lock"), pytest.raises(StateError, match="execution is active"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / "queue.sqlite3").read_bytes() == before
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
