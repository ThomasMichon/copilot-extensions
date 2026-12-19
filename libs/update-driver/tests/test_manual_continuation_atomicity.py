"""Atomicity and non-completed row validation tests for bounded manual continuation."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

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
@pytest.mark.parametrize(
    "corruption", ["corrupt_header", "malformed_pending_row", "overflow_timeout"],
)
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
    elif corruption == "malformed_pending_row":
        with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
            db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
    else:
        with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
            runner_doc = json.loads(
                db.execute("SELECT runner FROM requests WHERE id=?", (prior.id,)).fetchone()[0],
            )
            runner_doc["timeout"] = 10**400
            db.execute(
                "UPDATE requests SET runner=? WHERE id=?",
                (json.dumps(runner_doc), prior.id),
            )

    # Non-suite backend bypasses authority.submission()'s DB read so prepare_manual_enqueue()
    # exercises the guarded-corruption refusal directly before _continue_foundation().
    with pytest.raises(core.UnrecoverableQueueError):
        enqueue(
            RequestSpec("custom-non-suite-tool", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    current = foundation_status(root=root)
    assert current is not None and current.state == foundation_mode and current.fenced
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


@pytest.mark.parametrize("mode", ["enqueue", "run_explicit"])
@pytest.mark.parametrize("corruption", ["malformed_spec", "overflow_timeout", "nested_json"])
def test_malformed_never_started_pending_row_in_unguarded_queue_is_retained_before_admission(
    area: Path, mode: str, corruption: str,
) -> None:
    root = area / "unguarded-malformed-pending"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        if corruption == "malformed_spec":
            db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
        elif corruption == "nested_json":
            nested = "[" * 2500 + "]" * 2500
            db.execute("UPDATE requests SET spec=? WHERE id=?", (nested, prior.id))
        else:
            runner_doc = json.loads(
                db.execute("SELECT runner FROM requests WHERE id=?", (prior.id,)).fetchone()[0],
            )
            runner_doc["timeout"] = 10**400
            db.execute(
                "UPDATE requests SET runner=? WHERE id=?",
                (json.dumps(runner_doc), prior.id),
            )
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


@pytest.mark.parametrize("corruption", ["malformed_spec", "overflow_timeout"])
def test_malformed_never_started_pending_row_fails_closed_while_execution_lock_held(
    area: Path, corruption: str,
) -> None:
    root = area / "live-malformed-pending"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        if corruption == "malformed_spec":
            db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
        else:
            runner_doc = json.loads(
                db.execute("SELECT runner FROM requests WHERE id=?", (prior.id,)).fetchone()[0],
            )
            runner_doc["timeout"] = 10**400
            db.execute(
                "UPDATE requests SET runner=? WHERE id=?",
                (json.dumps(runner_doc), prior.id),
            )
    before = (root / "queue.sqlite3").read_bytes()

    with OperationLock(root / "execution.lock"), pytest.raises(StateError, match="execution is active"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / "queue.sqlite3").read_bytes() == before
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


@pytest.mark.parametrize("bad_entry", [foundation_state.ARTIFACT_DIRECTORY, continuation.RETAINED_DIRECTORY])
def test_invalid_path_rejected_even_when_execution_lock_is_busy(
    area: Path, bad_entry: str,
) -> None:
    root = area / "busy-bad-path"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    assert drain(root=root, executor=lambda tx: 0) == 0
    assert status(prior.id, root=root).state == "completed"
    (root / bad_entry).write_text("not a directory", encoding="utf-8")

    with OperationLock(root / "execution.lock"), pytest.raises(StateError, match="ordinary and unlinked"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert len(status(root=root)) == 1


def test_stale_fence_recovery_holds_single_execution_lock_lease(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "single-lease"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )

    target_lock = root / "execution.lock"
    events: list[str] = []
    real_acquire = OperationLock.acquire
    real_release = OperationLock.release

    def tracked_acquire(self: OperationLock) -> None:
        real_acquire(self)
        if self.path == target_lock:
            events.append("acquire")

    def tracked_release(self: OperationLock) -> None:
        if self.path == target_lock:
            events.append("release")
        real_release(self)

    monkeypatch.setattr(OperationLock, "acquire", tracked_acquire)
    monkeypatch.setattr(OperationLock, "release", tracked_release)

    admitted = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    assert admitted.state == "pending"
    assert events == ["acquire", "release"]
    assert not status(prior.id, root=root).unresolved
    current = foundation_status(root=root)
    assert current is not None and not current.fenced


def test_needs_manual_continuation_decodes_each_non_completed_row_once_with_history(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "single-pass"
    create_queue_directory(root)
    seed = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    assert drain(root=root, executor=lambda tx: 0) == 0
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        row = db.execute(
            "SELECT identity,spec,runner,created_at,started_at,finished_at FROM requests WHERE id=?",
            (seed.id,),
        ).fetchone()
        db.executemany(
            """INSERT INTO requests(id,identity,spec,runner,state,exit_code,created_at,started_at,finished_at)
            VALUES(?,?,?,?,'completed',0,?,?,?)""",
            [(f"{index:032x}", *row) for index in range(1, 201)],
        )
    pending = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    assert pending.state == "pending"

    decoded: list[str] = []
    real_request = core._request

    def counted_request(db_row: sqlite3.Row, db_root: Path) -> core.Request:
        req = real_request(db_row, db_root)
        decoded.append(req.id)
        return req

    monkeypatch.setattr(core, "_request", counted_request)
    assert continuation.needs_manual_continuation(root) is False
    assert decoded == [pending.id]


def test_path_lstat_io_error_rejects_before_releasing_queue_fence(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "lstat-error"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )
    target = root / continuation.RETAINED_DIRECTORY
    real_lstat = Path.lstat

    def failing_lstat(self: Path) -> object:
        if self == target:
            raise PermissionError("access denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", failing_lstat)
    with pytest.raises(StateError, match="retained uncertain state directory unavailable"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    assert status(prior.id, root=root).unresolved


def test_missing_authority_guard_with_malformed_pending_row_refuses_without_archiving(
    area: Path,
) -> None:
    root = area / "missing-guard"
    create_queue_directory(root)
    change_authority(
        "project", project="demo", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    prior = enqueue(
        RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
        runner=_runner(area), root=root,
    )
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
    (root / "authority.guard").unlink()
    before = (root / "queue.sqlite3").read_bytes()

    with pytest.raises(StateError, match="update authority guard is missing"):
        enqueue(
            RequestSpec("custom-non-suite-tool", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / "queue.sqlite3").read_bytes() == before
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


@pytest.mark.parametrize("failure", ["oserror", "snapshot_replaced"])
def test_transient_foundation_read_failure_preserves_foundation_and_queue_fences(
    area: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    root = area / "transient-foundation-read"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )
    foundation_before = (root / foundation_state.FILENAME).read_bytes()

    if failure == "oserror":
        def failing_open(_path: Path) -> object:
            raise PermissionError("temporary sharing violation")

        monkeypatch.setattr(foundation_state, "_open_read", failing_open)
    else:
        def failing_snapshot(_root: Path) -> foundation_state.FoundationOperation | None:
            raise foundation_state._SnapshotReplaced("changed during read")

        monkeypatch.setattr(foundation_state, "_read_snapshot", failing_snapshot)

    with pytest.raises(StateError):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
    assert status(prior.id, root=root).unresolved
    current = foundation_status(root=root)
    assert current is not None and current.state == "running" and current.fenced


def test_missing_authority_guard_with_malformed_authority_table_refuses_without_archiving(
    area: Path,
) -> None:
    root = area / "missing-guard-bad-table"
    create_queue_directory(root)
    change_authority(
        "project", project="demo", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute("DROP TABLE suite_authority")
    (root / "authority.guard").unlink()
    before = (root / "queue.sqlite3").read_bytes()

    with pytest.raises(StateError, match="update authority guard is missing"):
        enqueue(
            RequestSpec("custom-non-suite-tool", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert (root / "queue.sqlite3").read_bytes() == before
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


def test_pre_authority_retention_preflights_foundation_read_before_archiving_queue(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "pre-auth-foundation-read"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    (root / "queue.sqlite3").write_bytes(b"corrupt unguarded queue bytes")
    corrupt_before = (root / "queue.sqlite3").read_bytes()
    foundation_before = (root / foundation_state.FILENAME).read_bytes()

    def failing_open(_path: Path) -> object:
        raise PermissionError("temporary sharing violation")

    monkeypatch.setattr(foundation_state, "_open_read", failing_open)
    with pytest.raises(StateError):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    assert (root / "queue.sqlite3").read_bytes() == corrupt_before
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


def test_foundation_publish_failure_preserves_queue_fence_and_corrupt_queue(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "publish-fail-fenced"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )
    foundation_before = (root / foundation_state.FILENAME).read_bytes()

    def failing_publish(_temp: Path, _target: Path) -> None:
        raise PermissionError("sharing violation during publish")

    monkeypatch.setattr(foundation_state, "_publish", failing_publish)
    with pytest.raises(StateError, match="foundation progress persistence failed"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    assert status(prior.id, root=root).unresolved
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    current = foundation_status(root=root)
    assert current is not None and current.state == "running" and current.fenced

    corrupt_root = area / "archive-fail-preserves-foundation"
    create_queue_directory(corrupt_root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior_corrupt = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=corrupt_root)
    with OperationLock(corrupt_root / "execution.lock") as owned:
        foundation_state.begin(corrupt_root, DIGEST, owned)
    with closing(sqlite3.connect(corrupt_root / "queue.sqlite3")) as db, db:
        db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior_corrupt.id,))
    corrupt_foundation_before = (corrupt_root / foundation_state.FILENAME).read_bytes()

    def failing_retain(*_args: Any, **_kwargs: Any) -> Path:
        raise StateError("simulated archive move failure")

    monkeypatch.setattr(continuation, "_retain_files", failing_retain)
    with pytest.raises(StateError, match="simulated archive move failure"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=corrupt_root,
        )
    monkeypatch.undo()
    assert (corrupt_root / foundation_state.FILENAME).read_bytes() == corrupt_foundation_before
    still_fenced = foundation_status(root=corrupt_root)
    assert still_fenced is not None and still_fenced.fenced


def test_restart_settlement_publish_failure_does_not_overwrite_with_operator_repair(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "restart-publish-fail"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)

    next_boot = "linux:22222222-2222-4222-8222-222222222222"
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: next_boot)
    real_publish = foundation_state._publish
    publish_calls = 0

    def fail_after_replace(temp: Path, target: Path) -> None:
        nonlocal publish_calls
        publish_calls += 1
        real_publish(temp, target)
        raise OSError("directory fsync failed after atomic replace")

    monkeypatch.setattr(foundation_state, "_publish", fail_after_replace)
    with (
        OperationLock(root / "execution.lock") as owned,
        pytest.raises(foundation_state.FoundationStateError, match="persistence failed"),
    ):
        foundation_state.release_for_manual_continuation(root, owned)
    monkeypatch.undo()
    assert publish_calls == 1
    settled = foundation_status(root=root)
    assert settled is not None
    assert settled.settled_boot_id == next_boot and settled.settled_at is not None
    assert settled.recovery_authority is None and settled.released_at is None


def test_foundation_replacement_during_boot_observation_aborts_without_overwriting(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "replaced-during-boot"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with OperationLock(root / "execution.lock") as owned:
        op = foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )

    replaced_doc = json.loads((root / foundation_state.FILENAME).read_text(encoding="utf-8"))
    replaced_doc["operation_id"] = "f" * 32
    replaced_bytes = (json.dumps(replaced_doc, sort_keys=True) + "\n").encode("utf-8")

    def replace_during_foundation_boot(
        _operation: foundation_state.FoundationOperation, _current: str | None,
    ) -> str | None:
        (root / foundation_state.FILENAME).write_bytes(replaced_bytes)
        return None

    monkeypatch.setattr(foundation_state, "_different_boot", replace_during_foundation_boot)
    with pytest.raises(StateError, match="changed during manual continuation"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    assert (root / foundation_state.FILENAME).read_bytes() == replaced_bytes
    assert op.operation_id != "f" * 32
    assert status(prior.id, root=root).unresolved


def test_busy_reader_blocks_before_foundation_publish(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "busy-reader"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )
    foundation_before = (root / foundation_state.FILENAME).read_bytes()

    real_db = core._database

    @contextmanager
    def short_busy_db(*args: Any, **kwargs: Any) -> Iterator[sqlite3.Connection]:
        with real_db(*args, **kwargs) as conn:
            conn.execute("PRAGMA busy_timeout=50")
            yield conn

    # A concurrent SQLite reader holds a SHARED lock; BEGIN EXCLUSIVE fails
    # before foundation publication runs.
    reader = sqlite3.connect(f"{(root / 'queue.sqlite3').as_uri()}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM requests").fetchone()
        monkeypatch.setattr(core, "_database", short_busy_db)
        with pytest.raises(StateError):
            enqueue(
                RequestSpec("engine", cwd=str(area), repair=True),
                runner=_runner(area), root=root,
            )
    finally:
        reader.close()
    monkeypatch.undo()
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    assert status(prior.id, root=root).unresolved


def test_commit_failure_after_foundation_publish_keeps_queue_fenced_and_retries_cleanly(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "commit-fail-after-publish"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )

    real_db = core._database
    failed_once = False

    class _FailingCommitConnection:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def commit(self) -> None:
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                # Verify foundation release was already published before SQLite commit.
                published = foundation_status(root=root)
                assert published is not None and not published.fenced
                self._inner.rollback()
                raise sqlite3.OperationalError("simulated commit I/O failure")
            self._inner.commit()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    @contextmanager
    def failing_commit_db(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with real_db(*args, **kwargs) as conn:
            if kwargs.get("writable"):
                yield _FailingCommitConnection(conn)
            else:
                yield conn

    monkeypatch.setattr(core, "_database", failing_commit_db)
    with pytest.raises(StateError, match="state failure"):
        enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    assert failed_once is True
    assert len(status(root=root)) == 1
    assert status(prior.id, root=root).unresolved
    with pytest.raises(core.InterruptedError, match="fenced"):
        enqueue(RequestSpec("engine", argv=("--auto",), cwd=str(area)), runner=_runner(area), root=root)

    executed: list[str] = []
    admitted = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    assert not status(prior.id, root=root).unresolved
    assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
    assert executed == [admitted.id]


def test_healthy_manual_submission_skips_exclusive_lock_under_concurrent_reader(
    area: Path,
) -> None:
    root = area / "healthy-reader"
    create_queue_directory(root)
    seed = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    assert drain(root=root, executor=lambda tx: 0) == 0
    assert status(seed.id, root=root).state == "completed"

    reader = sqlite3.connect(f"{(root / 'queue.sqlite3').as_uri()}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM requests").fetchone()
        with OperationLock(root / "execution.lock") as owned:
            continuation.continue_manual_state(root, custody=owned, authority_held=True)
    finally:
        reader.close()


@pytest.mark.parametrize("lock_busy", [False, True])
@pytest.mark.parametrize("corruption", ["missing", "zero_byte", "standalone_v4"])
def test_guarded_root_missing_or_unconfigured_queue_db_refuses_without_mutating_foundation(
    area: Path, monkeypatch: pytest.MonkeyPatch, lock_busy: bool, corruption: str,
) -> None:
    root = area / f"guarded-bad-db-{corruption}-{lock_busy}"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    change_authority(
        "project", project="demo", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    foundation_before = (root / foundation_state.FILENAME).read_bytes()
    db_path = root / "queue.sqlite3"
    if corruption == "missing":
        db_path.unlink()
        expected = "update authority database is missing"
    elif corruption == "zero_byte":
        db_path.write_bytes(b"")
        expected = "update authority transition is incomplete"
    else:
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("PRAGMA user_version=4")
        expected = "update authority transition is incomplete"

    if lock_busy:
        with (
            OperationLock(root / "execution.lock"),
            pytest.raises(StateError, match=expected),
        ):
            enqueue(
                RequestSpec("custom-non-suite-tool", cwd=str(area), repair=True),
                runner=_runner(area), root=root,
            )
    else:
        with pytest.raises(StateError, match=expected):
            enqueue(
                RequestSpec("custom-non-suite-tool", cwd=str(area), repair=True),
                runner=_runner(area), root=root,
            )
    if corruption == "missing":
        assert not db_path.exists()
    elif corruption == "zero_byte":
        assert db_path.read_bytes() == b""
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before


def test_recover_after_restart_reports_boot_probe_failure_explicitly(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "boot-probe-fail"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)

    def failing_boot() -> str:
        raise RuntimeError("boot probe offline")

    monkeypatch.setattr(boot, "kernel_boot_identity", failing_boot)
    with (
        OperationLock(root / "execution.lock") as owned,
        pytest.raises(foundation_state.FoundationStateError, match="foundation boot evidence unavailable"),
    ):
        foundation_state.recover_after_restart(root, owned)
    with OperationLock(root / "execution.lock") as owned:
        released = foundation_state.release_for_manual_continuation(root, owned)
    assert released is not None and released.recovery_authority == "operator_repair"


@pytest.mark.parametrize("mode", ["enqueue", "run_explicit"])
def test_public_api_publish_failure_after_pre_authority_archive_resumes_cleanly_on_retry(
    area: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    root = area / f"public-publish-retry-{mode}"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    (root / "queue.sqlite3").write_bytes(b"corrupt unguarded queue bytes")
    corrupt_bytes = (root / "queue.sqlite3").read_bytes()
    foundation_before = (root / foundation_state.FILENAME).read_bytes()

    def failing_publish(_temp: Path, _target: Path) -> None:
        raise PermissionError("sharing violation during publish")

    monkeypatch.setattr(foundation_state, "_publish", failing_publish)
    # Pre-authority retention intentionally archives the unguarded corrupt queue
    # once foundation path/read preflight passes; foundation stays fenced on publish
    # failure so automatic admission remains blocked and retry recovers cleanly.
    with pytest.raises(StateError, match="foundation progress persistence failed"):
        if mode == "enqueue":
            enqueue(
                RequestSpec("engine", cwd=str(area), repair=True),
                runner=_runner(area), root=root,
            )
        else:
            run_explicit(
                RequestSpec("engine", cwd=str(area), repair=True),
                runner=_runner(area), root=root, executor=lambda tx: 0,
            )
    monkeypatch.undo()
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    assert (retained[0] / "queue.sqlite3").read_bytes() == corrupt_bytes
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    current = foundation_status(root=root)
    assert current is not None and current.fenced

    executed: list[str] = []
    if mode == "enqueue":
        admitted = enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
        assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
        assert executed == [admitted.id]
    else:
        result = run_explicit(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root, executor=lambda tx: _record(executed, tx),
        )
        assert executed == [result.id] and result.exit_code == 0
    released = foundation_status(root=root)
    assert released is not None and not released.fenced


@pytest.mark.parametrize("mode", ["enqueue", "run_explicit"])
def test_stale_running_row_recovers_via_enqueue_and_run_explicit(
    area: Path, mode: str,
) -> None:
    root = area / f"stale-running-{mode}"
    create_queue_directory(root)
    prior = enqueue(RequestSpec("engine", cwd=str(area)), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='running',started_at=1,boot_id=? WHERE id=?",
            (BOOT, prior.id),
        )

    executed: list[str] = []
    if mode == "enqueue":
        admitted = enqueue(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
        assert not status(prior.id, root=root).unresolved
        assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
        assert executed == [admitted.id]
    else:
        result = run_explicit(
            RequestSpec("engine", cwd=str(area), repair=True),
            runner=_runner(area), root=root, executor=lambda tx: _record(executed, tx),
        )
        assert not status(prior.id, root=root).unresolved
        assert executed == [result.id] and result.exit_code == 0


def test_queue_lstat_io_error_refuses_before_releasing_foundation_fence(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "queue-lstat-error"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    foundation_before = (root / foundation_state.FILENAME).read_bytes()
    target = root / "queue.sqlite3"
    real_lstat = Path.lstat

    def failing_lstat(self: Path) -> object:
        if self == target:
            raise PermissionError("access denied on queue")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", failing_lstat)
    with pytest.raises(StateError, match="queue unavailable"):
        enqueue(
            RequestSpec("custom-non-suite-tool", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    monkeypatch.undo()
    assert (root / foundation_state.FILENAME).read_bytes() == foundation_before
    current = foundation_status(root=root)
    assert current is not None and current.fenced
