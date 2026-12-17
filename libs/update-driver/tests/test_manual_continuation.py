"""Bounded manual continuation through stale/unsupported queue and foundation state."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_procutil import no_window_kwargs
from single_instance_lease.operation import OperationLock
from update_driver import (
    InterruptedError, RequestSpec, StateError, TrustedRunner, boot,
    change_authority, core, drain, enqueue, foundation_state,
    foundation_status, run_explicit, status,
)
from update_driver import _continuation as continuation
from update_driver._directory import create_queue_directory
from test_operator_recovery import fenced

BOOT = "linux:11111111-1111-4111-8111-111111111111"
NEXT_BOOT = "linux:22222222-2222-4222-8222-222222222222"
DIGEST = "a" * 64


def _runner(area: Path) -> TrustedRunner:
    return TrustedRunner((sys.executable, "-c", "pass"), str(area))


def _record(bucket: list[str], tx: core.Transaction) -> int:
    bucket.append(tx.request.id)
    return 0


def _legacy_schema_two(area: Path) -> Path:
    root = area / "state"
    root.mkdir()
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            """CREATE TABLE requests (
            id TEXT PRIMARY KEY, identity TEXT NOT NULL, spec TEXT NOT NULL,
            runner TEXT NOT NULL, state TEXT NOT NULL
            CHECK(state IN ('pending','running','completed','interrupted','blocked')),
            exit_code INTEGER, error TEXT, created_at REAL NOT NULL,
            started_at REAL, finished_at REAL, boot_id TEXT,
            settled_boot_id TEXT, settled_at REAL)"""
        )
        db.execute("CREATE UNIQUE INDEX pending_identity ON requests(identity) WHERE state='pending'")
        db.execute("PRAGMA user_version=2")
    return root


@pytest.mark.parametrize("schema", [2, 3, 4])
@pytest.mark.parametrize("state", ["running", "interrupted", "blocked"])
def test_manual_enqueue_continues_past_unsettled_queue_without_replay(
    area: Path, monkeypatch: pytest.MonkeyPatch, schema: int, state: str,
) -> None:
    root, old_id = fenced(area, schema=schema, state=state)
    monkeypatch.setattr(
        boot, "kernel_boot_identity",
        lambda: (_ for _ in ()).throw(RuntimeError("boot id unavailable")),
    )
    with pytest.raises(InterruptedError, match="fenced"):
        enqueue(RequestSpec("engine", argv=("--auto",)), runner=_runner(area), root=root)

    manual = enqueue(
        RequestSpec("engine", argv=("--force",), cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    old = status(old_id, root=root)
    assert old.state == ("interrupted" if state == "running" else state)
    assert old.exit_code is None
    assert old.error == "old preparation failure"
    assert old.settled_at is None and old.settled_boot_id is None and old.settlement_kind is None
    assert old.recovery_authority == "operator_repair" and old.released_at is not None
    assert not old.unresolved

    monkeypatch.undo()
    executed: list[str] = []
    assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
    assert executed == [manual.id]
    assert status(manual.id, root=root).state == "completed"
    assert status(old_id, root=root) == old


def test_manual_enqueue_prefers_restart_settlement_as_optimization(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _legacy_schema_two(area)
    old = enqueue(RequestSpec("fixture"), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,boot_id=?,error='crash' WHERE id=?",
            (BOOT, old.id),
        )
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: NEXT_BOOT)
    manual = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root,
    )
    settled = status(old.id, root=root)
    assert settled.state == "interrupted" and settled.exit_code is None
    assert settled.settled_boot_id == NEXT_BOOT and settled.settled_at is not None
    assert settled.settlement_kind == "kernel_restart"
    assert settled.recovery_authority is None and settled.released_at is None
    assert manual.state == "pending"


def test_manual_enqueue_continues_past_unsettled_foundation_same_and_new_boot(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "state"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        running = foundation_state.begin(root, DIGEST, owned)
    with pytest.raises(InterruptedError, match="foundation"):
        enqueue(RequestSpec("engine", argv=("--auto",)), runner=_runner(area), root=root)

    manual = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root,
    )
    released = foundation_status(root=root)
    assert released is not None
    assert released.operation_id == running.operation_id
    assert released.state == "interrupted" and released.exit_code is None
    assert released.settled_at is None and released.settled_boot_id is None
    assert released.recovery_authority == "operator_repair" and released.released_at is not None
    assert not released.fenced
    executed: list[str] = []
    assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
    assert executed == [manual.id]
    with OperationLock(root / "execution.lock") as owned:
        fresh = foundation_state.begin(root, "b" * 64, owned)
        completed = foundation_state.finish(root, fresh, owned, exit_code=0)
    raw = json.loads((root / foundation_state.FILENAME).read_text(encoding="utf-8"))
    assert "recovery_authority" not in raw and "released_at" not in raw
    assert completed.state == "completed" and not completed.fenced


def test_manual_foundation_prefers_restart_settlement_when_boot_changed(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "state"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        running = foundation_state.begin(root, DIGEST, owned)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: NEXT_BOOT)
    enqueue(RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root)
    settled = foundation_status(root=root)
    assert settled is not None
    assert settled.operation_id == running.operation_id
    assert settled.settled_boot_id == NEXT_BOOT and settled.settled_at is not None
    assert settled.recovery_authority is None and settled.released_at is None
    assert not settled.fenced


@pytest.mark.parametrize("kind", ["corrupt_bytes", "unsupported_version", "malformed_row", "orphan_wal"])
def test_manual_continuation_retains_corrupt_or_unsupported_queue_in_same_root(
    area: Path, kind: str,
) -> None:
    root = area / "state"
    create_queue_directory(root)
    if kind == "orphan_wal":
        (root / "queue.sqlite3-wal").write_bytes(b"orphaned wal bytes")
        expected_file = "queue.sqlite3-wal"
        expected_bytes = b"orphaned wal bytes"
    elif kind == "corrupt_bytes":
        (root / "queue.sqlite3").write_bytes(b"not a valid sqlite database")
        expected_file = "queue.sqlite3"
        expected_bytes = b"not a valid sqlite database"
    else:
        prior = enqueue(RequestSpec("fixture"), runner=_runner(area), root=root)
        with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
            if kind == "unsupported_version":
                db.execute("PRAGMA user_version=999")
            else:
                db.execute("UPDATE requests SET spec='{}' WHERE id=?", (prior.id,))
        expected_file = "queue.sqlite3"
        expected_bytes = (root / "queue.sqlite3").read_bytes()

    if kind != "orphan_wal":
        with pytest.raises(StateError):
            status(root=root)
        with pytest.raises(StateError):
            enqueue(RequestSpec("engine", argv=("--auto",)), runner=_runner(area), root=root)

    manual = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root,
    )
    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    meta = json.loads((retained[0] / "metadata.json").read_text(encoding="utf-8"))
    assert meta["schema"] == continuation.RETAINED_SCHEMA
    assert meta["kind"] == "queue" and meta["outcome"] == "unknown" and meta["replayed"] is False
    assert (retained[0] / expected_file).read_bytes() == expected_bytes
    executed: list[str] = []
    assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
    assert executed == [manual.id]
    assert status(manual.id, root=root).state == "completed"


@pytest.mark.parametrize("with_artifacts", [False, True])
@pytest.mark.parametrize("kind", ["corrupt_json", "unsupported_version", "missing_with_artifacts"])
def test_manual_continuation_retains_unrecoverable_foundation_preserving_slots(
    area: Path, with_artifacts: bool, kind: str,
) -> None:
    if kind == "missing_with_artifacts" and not with_artifacts:
        pytest.skip("missing progress without artifacts is clean empty state")
    root = area / "state"
    create_queue_directory(root)
    slot_file = root / "foundation" / "versions" / "foundation-old" / "marker.txt"
    if with_artifacts:
        slot_file.parent.mkdir(parents=True)
        slot_file.write_text("existing-slot-intact", encoding="utf-8")
    progress = root / foundation_state.FILENAME
    if kind == "corrupt_json":
        progress.write_bytes(b"{broken-json")
    elif kind == "unsupported_version":
        progress.write_text(json.dumps({"schema": foundation_state.SCHEMA, "version": 99}), encoding="utf-8")

    with pytest.raises(StateError):
        enqueue(RequestSpec("engine", argv=("--auto",)), runner=_runner(area), root=root)

    manual = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root,
    )
    if kind != "missing_with_artifacts":
        retained = list((root / continuation.RETAINED_DIRECTORY).glob("foundation-*"))
        assert len(retained) == 1
        meta = json.loads((retained[0] / "metadata.json").read_text(encoding="utf-8"))
        assert meta["kind"] == "foundation" and meta["outcome"] == "unknown" and meta["replayed"] is False
        assert (retained[0] / foundation_state.FILENAME).exists()
    if with_artifacts:
        assert slot_file.read_text(encoding="utf-8") == "existing-slot-intact"
        current = foundation_status(root=root)
        assert current is not None and not current.fenced
        assert current.state == "interrupted" and current.exit_code is None
        assert current.recovery_authority == "operator_repair" and current.released_at is not None
    else:
        assert foundation_status(root=root) is None
    executed: list[str] = []
    assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
    assert executed == [manual.id]


def test_manual_continuation_never_steals_live_custody_or_interrupts_active_writer(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, old_id = fenced(area, schema=4, state="interrupted")
    before = (root / "queue.sqlite3").read_bytes()
    with OperationLock(root / "execution.lock"):
        with pytest.raises(StateError, match="execution is active"):
            enqueue(RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root)
    assert (root / "queue.sqlite3").read_bytes() == before
    assert status(old_id, root=root).unresolved

    # Live healthy running foundation still lets manual request queue behind it without interrupting.
    live_root = area / "live"
    create_queue_directory(live_root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(live_root / "execution.lock") as owned:
        running = foundation_state.begin(live_root, DIGEST, owned)
        queued = enqueue(
            RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=live_root,
        )
        assert queued.state == "pending"
        assert foundation_status(root=live_root) == running
        foundation_state.finish(live_root, running, owned, exit_code=0)


def test_automatic_only_hold_remains_intact_across_manual_continuation(area: Path) -> None:
    root, _ = fenced(area, schema=4, state="interrupted")
    switch = area / "killswitch.json"
    switch.write_text('{"active":true}', encoding="utf-8")

    with pytest.raises(InterruptedError, match="fenced"):
        enqueue(
            RequestSpec("engine", argv=("--auto",), cwd=str(area), killswitch_path=str(switch)),
            runner=_runner(area), root=root,
        )

    manual = enqueue(
        RequestSpec("engine", argv=("--force",), cwd=str(area), killswitch_path=str(switch), repair=True),
        runner=_runner(area), root=root,
    )
    ran: list[str] = []
    assert drain(root=root, executor=lambda tx: _record(ran, tx)) == 0
    assert ran == [manual.id]
    assert status(manual.id, root=root).exit_code == 0

    auto = enqueue(
        RequestSpec("engine", argv=("--auto",), cwd=str(area), killswitch_path=str(switch)),
        runner=_runner(area), root=root,
    )
    assert drain(root=root, executor=lambda tx: _record(ran, tx)) == 0
    assert ran == [manual.id]
    auto_result = status(auto.id, root=root)
    assert auto_result.state == "completed" and auto_result.exit_code == 3


def test_manual_continuation_preserves_update_authority_and_refuses_corrupt_guarded_db(
    area: Path,
) -> None:
    root = area / "guarded"
    create_queue_directory(root)
    change_authority(
        "project", project="demo", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    prior = enqueue(
        RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
        runner=_runner(area), root=root,
    )
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )
    # Unauthorized direct-writer manual request must still be refused without releasing fence.
    with pytest.raises(StateError, match="authority"):
        enqueue(
            RequestSpec("owning-plugin-provision", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert status(prior.id, root=root).unresolved

    # Authorized project manual request releases fence and keeps project authority intact.
    authorized = enqueue(
        RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
        runner=_runner(area), root=root,
    )
    assert not status(prior.id, root=root).unresolved
    assert core.current_authority(root=root).mode == "project"
    assert authorized.state == "pending"

    # Corrupt database under active authority guard must refuse rather than discarding the guard.
    (root / "queue.sqlite3").write_bytes(b"corrupt guarded db")
    with pytest.raises(StateError):
        enqueue(
            RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
            runner=_runner(area), root=root,
        )
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


def test_explicit_foreground_manual_continuation_preserves_idle_and_authority_boundaries(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "state"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            """CREATE TABLE requests (
            id TEXT PRIMARY KEY, identity TEXT NOT NULL, spec TEXT NOT NULL,
            runner TEXT NOT NULL, state TEXT NOT NULL
            CHECK(state IN ('pending','running','completed','interrupted','blocked')),
            exit_code INTEGER, error TEXT, created_at REAL NOT NULL,
            started_at REAL, finished_at REAL, boot_id TEXT,
            settled_boot_id TEXT, settled_at REAL, settlement_kind TEXT,
            recovery_authority TEXT, released_at REAL)"""
        )
        db.execute("CREATE UNIQUE INDEX pending_identity ON requests(identity) WHERE state='pending'")
        db.execute(f"PRAGMA user_version={core.SCHEMA}")
        spec_json = core._json({"backend": "fixture", "argv": [], "project": "", "cwd": "", "source": "", "context": []})
        runner_json = core._json({"argv": [sys.executable, "-c", "pass"], "cwd": str(area), "timeout": 7200, "env": [], "context_keys": []})
        import hashlib
        old_id = "1" * 32
        identity = hashlib.sha256((spec_json + "\n" + runner_json).encode()).hexdigest()
        db.execute(
            """INSERT INTO requests(id,identity,spec,runner,state,error,created_at,started_at,finished_at)
            VALUES(?,?,?,?,'interrupted','prior crash',1,1,2)""",
            (old_id, identity, spec_json, runner_json),
        )
    executed: list[str] = []
    result = run_explicit(
        RequestSpec("source-recovery", cwd=str(area), repair=True),
        runner=_runner(area), root=root, executor=lambda tx: _record(executed, tx),
    )
    assert executed == [result.id]
    assert result.state == "completed" and result.exit_code == 0
    assert not status(old_id, root=root).unresolved
    current_foundation = foundation_status(root=root)
    assert current_foundation is not None and not current_foundation.fenced

    # Clean pending peer still blocks request-local foreground execution without draining it.
    pending = enqueue(RequestSpec("fixture"), runner=_runner(area), root=root)
    with pytest.raises(StateError, match="idle"):
        run_explicit(
            RequestSpec("source-recovery", cwd=str(area), repair=True),
            runner=_runner(area), root=root, executor=lambda tx: pytest.fail("peer drained"),
        )
    assert status(pending.id, root=root).state == "pending"


@pytest.mark.parametrize("mutation", [
    {"recovery_authority": "operator_repair", "released_at": None},
    {"recovery_authority": None, "released_at": 10.0},
    {"recovery_authority": "native_scope", "released_at": 10.0},
    {"recovery_authority": "operator_repair", "released_at": -1.0},
    {"recovery_authority": "operator_repair", "released_at": 10.0, "settled_boot_id": NEXT_BOOT, "settled_at": 11.0},
    {"recovery_authority": "operator_repair", "released_at": 10.0, "state": "completed", "exit_code": 0, "error": None},
    {"boot_id": None},
])
def test_malformed_foundation_release_metadata_is_rejected(
    area: Path, mutation: dict[str, object],
) -> None:
    doc: dict[str, object] = {
        "schema": foundation_state.SCHEMA,
        "version": foundation_state.VERSION,
        "operation_id": "a" * 32,
        "source_hash": DIGEST,
        "boot_id": BOOT,
        "state": "interrupted",
        "started_at": 1.0,
        "finished_at": 2.0,
        "exit_code": None,
        "error": "owner_lost_custody",
        "settled_boot_id": None,
        "settled_at": None,
    }
    doc.update(mutation)
    with pytest.raises(foundation_state.FoundationStateError):
        foundation_state._validate(doc)


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell native foundation parity")
def test_windows_native_foundation_reader_accepts_released_record_and_allows_begin(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "win-native"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
        released = foundation_state.release_for_manual_continuation(root, owned)
    assert released is not None and not released.fenced
    foundation_ps1 = Path(__file__).resolve().parents[1] / "src" / "update_driver" / "foundation.ps1"
    script = (
        f". '{foundation_ps1}'\n"
        f"$raw = [CopilotExtensions.NativeFoundationState]::Read('{root}')\n"
        "$obj = $raw | ConvertFrom-Json\n"
        "if ($obj.recovery_authority -cne 'operator_repair' -or $null -eq $obj.released_at) { throw 'missing release' }\n"
        f"$started = [CopilotExtensions.NativeFoundationState]::BeginCold('{root}', '{'b' * 64}', {{}})\n"
        "$startedObj = $started | ConvertFrom-Json\n"
        "if ($startedObj.state -cne 'running' -or $null -ne $startedObj.PSObject.Properties['recovery_authority']) { throw 'bad new begin' }\n"
        "Write-Output 'NATIVE_PARITY_OK'\n"
    )
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NATIVE_PARITY_OK" in result.stdout


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Bash native foundation parity")
def test_linux_native_foundation_reader_accepts_released_record_and_allows_begin(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "linux-native"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.begin(root, DIGEST, owned)
        released = foundation_state.release_for_manual_continuation(root, owned)
    assert released is not None and not released.fenced
    foundation_sh = Path(__file__).resolve().parents[1] / "src" / "update_driver" / "foundation.sh"
    script = (
        f"set -euo pipefail\n"
        f"source '{foundation_sh}'\n"
        f"read_native_foundation_progress '{root}'\n"
        "[[ \"$__foundation_present\" == 1 ]]\n"
        "[[ \"${__foundation_value[recovery_authority]}\" == operator_repair ]]\n"
        "! _native_foundation_fenced\n"
        "echo NATIVE_LINUX_PARITY_OK\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NATIVE_LINUX_PARITY_OK" in result.stdout


def test_transient_sqlite_lock_timeout_never_archives_live_queue(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "locked"
    create_queue_directory(root)
    healthy = enqueue(RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root)
    db_path = root / "queue.sqlite3"
    before = db_path.read_bytes()

    real_connect = sqlite3.connect

    def locked_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked_connect)
    with pytest.raises(StateError):
        core.current_authority(root=root, manual_continuation=True)
    with pytest.raises(StateError):
        enqueue(RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root)
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
    assert db_path.read_bytes() == before
    assert status(healthy.id, root=root).state == "pending"


def test_pristine_uncommitted_first_publication_queue_is_never_archived(area: Path) -> None:
    root = area / "pristine"
    create_queue_directory(root)
    db_path = root / "queue.sqlite3"
    # Empty newly created SQLite database before first CREATE TABLE commits.
    with closing(sqlite3.connect(db_path)):
        pass
    assert db_path.exists()
    assert not continuation.needs_pre_authority_retention(root)
    assert not continuation.needs_manual_continuation(root)
    assert not core.current_authority(root=root, manual_continuation=True).configured
    continuation.continue_manual_state(root)
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
    assert db_path.exists()
    admitted = enqueue(
        RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root,
    )
    assert status(admitted.id, root=root).state == "pending"


def test_standalone_explicit_repair_normalizes_direct_writer_authority(area: Path) -> None:
    root = area / "standalone"
    create_queue_directory(root)
    change_authority(
        "standalone", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    prior = enqueue(
        RequestSpec("owning-plugin-provision", cwd=str(area), authority="standalone"),
        runner=_runner(area), root=root,
    )
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
            (prior.id,),
        )
    executed: list[str] = []
    # Empty authority="" must be normalized to "standalone" before refusal check.
    result = run_explicit(
        RequestSpec("owning-plugin-provision", cwd=str(area), repair=True),
        runner=_runner(area), root=root, executor=lambda tx: _record(executed, tx),
    )
    assert executed == [result.id]
    assert result.state == "completed" and result.exit_code == 0
    assert result.spec.authority == "standalone"
    assert not status(prior.id, root=root).unresolved
    assert core.current_authority(root=root).mode == "standalone"


def test_current_authority_manual_continuation_recovers_corrupt_unguarded_and_refuses_guarded(
    area: Path,
) -> None:
    root = area / "corrupt-auth"
    create_queue_directory(root)
    db_path = root / "queue.sqlite3"
    db_path.write_bytes(b"corrupt queue bytes")
    with pytest.raises(StateError):
        core.current_authority(root=root)
    assert db_path.exists()
    selected = core.current_authority(root=root, manual_continuation=True)
    assert not selected.configured
    assert not db_path.exists()
    assert len(list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))) == 1

    guarded_root = area / "guarded-corrupt-auth"
    create_queue_directory(guarded_root)
    change_authority(
        "project", project="demo", root=guarded_root, timeout=1, verify_capabilities=lambda _d: True,
    )
    (guarded_root / "queue.sqlite3").write_bytes(b"corrupt guarded queue")
    with pytest.raises(StateError):
        core.current_authority(root=guarded_root, manual_continuation=True)
    assert not (guarded_root / continuation.RETAINED_DIRECTORY).exists()


def test_hot_rollback_journal_recovers_writable_without_archiving_committed_requests(
    area: Path,
) -> None:
    root = area / "hot-journal"
    create_queue_directory(root)
    committed = enqueue(
        RequestSpec("engine", argv=("--force",), cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    assert drain(root=root, executor=lambda tx: 0) == 0
    db_path = root / "queue.sqlite3"
    journal_path = root / "queue.sqlite3-journal"
    # Materialize a genuine SQLite hot rollback journal (SQLITE_READONLY_ROLLBACK)
    # by spilling dirty pages under a small page cache.
    with closing(sqlite3.connect(db_path)) as seed_db, seed_db:
        seed_row = seed_db.execute(
            "SELECT identity,spec,runner,created_at,started_at,finished_at FROM requests WHERE id=?",
            (committed.id,),
        ).fetchone()
        seed_db.executemany(
            """INSERT INTO requests(id,identity,spec,runner,state,exit_code,error,created_at,started_at,finished_at)
            VALUES(?,?,?,?,'completed',0,?,?,?,?)""",
            [(f"{idx:032x}", seed_row[0], seed_row[1], seed_row[2], "x" * 1024, seed_row[3], seed_row[4], seed_row[5])
             for idx in range(1, 41)],
        )
    writer = sqlite3.connect(db_path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("PRAGMA locking_mode=NORMAL")
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany(
            "UPDATE requests SET error=? WHERE id=?",
            [("y" * 1024, f"{idx:032x}") for idx in range(1, 41)],
        )
        assert journal_path.is_file() and journal_path.stat().st_size > 0
        crashed_db = db_path.read_bytes()
        crashed_journal = journal_path.read_bytes()
        writer.execute("ROLLBACK")
    finally:
        writer.close()
    db_path.write_bytes(crashed_db)
    journal_path.write_bytes(crashed_journal)

    with pytest.raises(core.HotJournalRecoveryError):
        status(root=root)
    with pytest.raises(StateError):
        core.current_authority(root=root)
    with pytest.raises(StateError):
        enqueue(RequestSpec("engine", argv=("--auto",), cwd=str(area)), runner=_runner(area), root=root)
    assert not (root / continuation.RETAINED_DIRECTORY).exists()

    # Manual authority lookup recovers the hot journal writable without archiving the healthy DB.
    assert not core.current_authority(root=root, manual_continuation=True).configured
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
    assert status(committed.id, root=root).state == "completed"
    assert status(committed.id, root=root).error is None

    # Repeat crash snapshot and verify direct enqueue(repair=True) also recovers writable cleanly.
    db_path.write_bytes(crashed_db)
    journal_path.write_bytes(crashed_journal)
    follow_up = enqueue(
        RequestSpec("engine", argv=("--force",), cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
    assert status(committed.id, root=root).state == "completed"
    assert status(follow_up.id, root=root).state == "pending"


def test_manual_authority_and_enqueue_do_not_scan_completed_history(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "history-bound"
    create_queue_directory(root)
    seed = enqueue(
        RequestSpec("engine", argv=("--force",), cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    assert drain(root=root, executor=lambda tx: 0) == 0
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        row = db.execute("SELECT identity,spec,runner,created_at,started_at,finished_at FROM requests WHERE id=?", (seed.id,)).fetchone()
        db.executemany(
            """INSERT INTO requests(id,identity,spec,runner,state,exit_code,created_at,started_at,finished_at)
            VALUES(?,?,?,?,'completed',0,?,?,?)""",
            [(f"{index:032x}", *row) for index in range(1, 201)],
        )

    calls = 0
    real_request = core._request

    def counted_request(db_row: sqlite3.Row, db_root: Path) -> core.Request:
        nonlocal calls
        calls += 1
        return real_request(db_row, db_root)

    monkeypatch.setattr(core, "_request", counted_request)
    assert not core.current_authority(root=root, manual_continuation=True).configured
    assert calls == 0

    admitted = enqueue(
        RequestSpec("engine", argv=("--force",), cwd=str(area), repair=True),
        runner=_runner(area), root=root,
    )
    assert admitted.state == "pending"
    assert calls == 1


def test_guarded_hot_journal_rejected_manual_submissions_preserve_both_fences(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = area / "guarded-hot-journal"
    create_queue_directory(root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    change_authority(
        "project", project="demo", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    prior = enqueue(
        RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
        runner=_runner(area), root=root,
    )
    assert drain(root=root, executor=lambda tx: 0) == 0
    with OperationLock(root / "execution.lock") as owned:
        foundation = foundation_state.begin(root, DIGEST, owned)
        foundation_state.finish(root, foundation, owned, exit_code=None, error="owner_lost_custody")
    db_path = root / "queue.sqlite3"
    journal_path = root / "queue.sqlite3-journal"
    with closing(sqlite3.connect(db_path)) as seed_db, seed_db:
        seed_row = seed_db.execute(
            "SELECT identity,spec,runner,created_at,started_at,finished_at FROM requests WHERE id=?",
            (prior.id,),
        ).fetchone()
        seed_db.execute(
            "UPDATE requests SET state='interrupted',exit_code=NULL,error='prior crash' WHERE id=?",
            (prior.id,),
        )
        seed_db.executemany(
            """INSERT INTO requests(id,identity,spec,runner,state,exit_code,error,created_at,started_at,finished_at)
            VALUES(?,?,?,?,'completed',0,?,?,?,?)""",
            [(f"{idx:032x}", seed_row[0], seed_row[1], seed_row[2], "x" * 1024, seed_row[3], seed_row[4], seed_row[5])
             for idx in range(1, 41)],
        )
    writer = sqlite3.connect(db_path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("PRAGMA locking_mode=NORMAL")
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany(
            "UPDATE requests SET error=? WHERE id=?",
            [("y" * 1024, f"{idx:032x}") for idx in range(1, 41)],
        )
        crashed_db = db_path.read_bytes()
        crashed_journal = journal_path.read_bytes()
        writer.execute("ROLLBACK")
    finally:
        writer.close()

    def restore_crash() -> None:
        db_path.write_bytes(crashed_db)
        journal_path.write_bytes(crashed_journal)

    # 1. Manual authority lookup recovers hot journal without releasing either fence.
    restore_crash()
    assert core.current_authority(root=root, manual_continuation=True).mode == "project"
    assert status(prior.id, root=root).unresolved
    current_foundation = foundation_status(root=root)
    assert current_foundation is not None and current_foundation.fenced

    # 2. Rejected direct-writer enqueue leaves both fences intact.
    restore_crash()
    with pytest.raises(StateError, match="authority"):
        enqueue(
            RequestSpec("owning-plugin-provision", cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
    assert status(prior.id, root=root).unresolved
    current_foundation = foundation_status(root=root)
    assert current_foundation is not None and current_foundation.fenced

    # 3. Rejected direct-writer run_explicit leaves both fences intact.
    restore_crash()
    with pytest.raises(StateError, match="authority"):
        run_explicit(
            RequestSpec("owning-plugin-provision", cwd=str(area), repair=True),
            runner=_runner(area), root=root, executor=lambda tx: pytest.fail("unauthorized executed"),
        )
    assert status(prior.id, root=root).unresolved
    current_foundation = foundation_status(root=root)
    assert current_foundation is not None and current_foundation.fenced

    # 4. Authorized project manual request recovers hot journal and releases both fences cleanly.
    restore_crash()
    admitted = enqueue(
        RequestSpec("engine", project="demo", cwd=str(area), authority="project", repair=True),
        runner=_runner(area), root=root,
    )
    assert admitted.state == "pending"
    assert not status(prior.id, root=root).unresolved
    current_foundation = foundation_status(root=root)
    assert current_foundation is not None and not current_foundation.fenced
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


@pytest.mark.parametrize("schema", [2, 3])
@pytest.mark.parametrize("mode", ["enqueue", "run_explicit"])
def test_malformed_completed_row_in_legacy_schema_is_retained_by_manual_continuation(
    area: Path, schema: int, mode: str,
) -> None:
    root = _legacy_schema_two(area)
    prior = enqueue(RequestSpec("fixture"), runner=_runner(area), root=root)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        if schema == 3:
            db.execute("ALTER TABLE requests ADD COLUMN settlement_kind TEXT")
            db.execute("PRAGMA user_version=3")
        db.execute(
            "UPDATE requests SET state='completed',exit_code=0,finished_at=2,spec='{}' WHERE id=?",
            (prior.id,),
        )
    before = (root / "queue.sqlite3").read_bytes()

    executed: list[str] = []
    if mode == "enqueue":
        admitted = enqueue(
            RequestSpec("engine", argv=("--force",), cwd=str(area), repair=True),
            runner=_runner(area), root=root,
        )
        assert drain(root=root, executor=lambda tx: _record(executed, tx)) == 0
        assert executed == [admitted.id]
        assert status(admitted.id, root=root).state == "completed"
    else:
        result = run_explicit(
            RequestSpec("source-recovery", cwd=str(area), repair=True),
            runner=_runner(area), root=root, executor=lambda tx: _record(executed, tx),
        )
        assert executed == [result.id]
        assert result.state == "completed" and result.exit_code == 0

    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    assert (retained[0] / "queue.sqlite3").read_bytes() == before


@pytest.mark.parametrize("mode", ["enqueue", "run_explicit"])
@pytest.mark.parametrize("condition", ["corrupt_queue", "fenced_queue", "fenced_foundation"])
def test_mixed_auto_and_repair_flags_never_run_manual_continuation(
    area: Path, monkeypatch: pytest.MonkeyPatch, mode: str, condition: str,
) -> None:
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    if condition == "corrupt_queue":
        root = area / "mixed-corrupt"
        create_queue_directory(root)
        (root / "queue.sqlite3").write_bytes(b"corrupt mixed bytes")
    elif condition == "fenced_queue":
        root, _ = fenced(area, schema=4, state="interrupted")
    else:
        root = area / "mixed-foundation"
        create_queue_directory(root)
        with OperationLock(root / "execution.lock") as owned:
            foundation = foundation_state.begin(root, DIGEST, owned)
            foundation_state.finish(root, foundation, owned, exit_code=None, error="owner_lost_custody")

    queue_before = (root / "queue.sqlite3").read_bytes() if (root / "queue.sqlite3").exists() else None
    foundation_before = (
        (root / foundation_state.FILENAME).read_bytes()
        if (root / foundation_state.FILENAME).exists() else None
    )
    mixed = RequestSpec("engine", ("--auto",), cwd=str(area), repair=True)
    with pytest.raises((StateError, InterruptedError)):
        if mode == "enqueue":
            enqueue(mixed, runner=_runner(area), root=root)
        else:
            run_explicit(mixed, runner=_runner(area), root=root, executor=lambda tx: 0)
    assert not (root / continuation.RETAINED_DIRECTORY).exists()
    if queue_before is not None:
        assert (root / "queue.sqlite3").read_bytes() == queue_before
    if foundation_before is not None:
        assert (root / foundation_state.FILENAME).read_bytes() == foundation_before


def test_release_aware_foundation_admission_replaces_without_incumbent_parser(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from update_driver import foundation_inputs
    from update_driver.participant import Witness

    plugin = Path(__file__).resolve().parents[1]
    common = area / "source"
    for directory, (pkg_name, dependencies) in foundation_inputs.PACKAGES.items():
        pkg_root = common / directory
        pkg_root.mkdir(parents=True)
        lines = [
            "[project]", f"name = {json.dumps(pkg_name)}", 'version = "1.0.0"',
            "dependencies = " + json.dumps(sorted(dependencies)), "[tool.uv.sources]",
        ]
        for dependency in sorted(dependencies):
            dep = dependency.split(";", 1)[0].strip()
            target = next(key for key, val in foundation_inputs.PACKAGES.items() if val[0] == dep)
            lines.append(f'{dep} = {{ path = "../{target}", editable = true }}')
        (pkg_root / "pyproject.toml").write_text("\n".join(lines), encoding="utf-8")
        (pkg_root / "source.py").write_text("pass\n", encoding="utf-8")
    source_plugin = common / "update-driver"
    (source_plugin / "scripts").mkdir()
    for support_name in foundation_inputs.SUPPORT:
        (source_plugin / "scripts" / support_name).write_text("# fixture\n", encoding="utf-8")
    digest = foundation_inputs.inspect(source_plugin).digest

    root = area / "pre-pr-replace"
    create_queue_directory(root)
    # Create a clean queue and a released 14-field foundation record (unknown to pre-PR 12-field parsers).
    prior_req = enqueue(RequestSpec("engine", cwd=str(area), repair=True), runner=_runner(area), root=root)
    assert drain(root=root, executor=lambda tx: 0) == 0
    assert status(prior_req.id, root=root).state == "completed"
    with OperationLock(root / "execution.lock") as owned:
        running = foundation_state.begin(root, digest, owned)
        released = foundation_state.release_for_manual_continuation(root, owned)
    assert released is not None and not released.fenced and released.recovery_authority == "operator_repair"
    raw_released = json.loads((root / foundation_state.FILENAME).read_text(encoding="utf-8"))
    assert len(raw_released) == 14  # pre-PR strict 12-field reader would reject this

    # Release-aware admission from the verified source closure admits replacement and emits clean 12-field running JSON.
    admit_script = plugin / "scripts" / "foundation-admit.py"
    with OperationLock(root / "execution.lock"):
        witness = Witness(root, running.operation_id)
        try:
            env = {**os.environ, **witness.environment()}
            result = subprocess.run(
                [
                    sys.executable, "-I", "-B", "-X", "utf8", str(admit_script),
                    "--root", str(root), "--source-hash", digest, "--source", str(source_plugin),
                ],
                env=env, capture_output=True, text=True, timeout=30, **no_window_kwargs(),
            )
            assert result.returncode == 0, result.stdout + result.stderr
            admitted = json.loads(result.stdout)
            assert admitted["state"] == "running" and admitted["source_hash"] == digest
            assert "recovery_authority" not in admitted and "released_at" not in admitted
            on_disk = json.loads((root / foundation_state.FILENAME).read_text(encoding="utf-8"))
            assert len(on_disk) == 12 and on_disk["state"] == "running"
        finally:
            witness.close()

    # Negative control: release-aware admission still refuses an unsettled queue fence.
    with OperationLock(root / "execution.lock") as owned:
        foundation_state.release_for_manual_continuation(root, owned)
    with closing(sqlite3.connect(root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',exit_code=NULL,error='fence' WHERE id=?",
            (prior_req.id,),
        )
    with OperationLock(root / "execution.lock"):
        witness = Witness(root, "f" * 32)
        try:
            env = {**os.environ, **witness.environment()}
            refused = subprocess.run(
                [
                    sys.executable, "-I", "-B", "-X", "utf8", str(admit_script),
                    "--root", str(root), "--source-hash", digest, "--source", str(source_plugin),
                ],
                env=env, capture_output=True, text=True, timeout=30, **no_window_kwargs(),
            )
            assert refused.returncode != 0
            assert "unsettled queue" in refused.stderr
        finally:
            witness.close()
