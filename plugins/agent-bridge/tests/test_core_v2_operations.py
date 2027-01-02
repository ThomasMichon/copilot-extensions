"""Focused tests for agent_bridge.core_v2.operations."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2 import (
    AsyncOperationCoordinator,
    OperationConflictError,
    OperationStatus,
    OperationStore,
    payload_hash,
)
from agent_bridge.core_v2.transports import TransportUnavailableError


def test_demotion_closes_exact_preparation_for_the_old_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd import diagnostics, routing

    who = os.getpid()
    successor = who + 1
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    routing.publish_active(tmp_path, bind="127.0.0.1", port=41001, pid=who, process_start_time=str(who))
    scope, alternate = "session:fixture", "unkeyed-end:fixture"
    with OperationStore(tmp_path / "core_v2.db") as store:
        store.end_writer_route = tmp_path
        store.acquire(scope=scope, dedup_key="old", kind="end-stop")
        store.acquire(scope=scope, dedup_key="late", kind="end-stop")
        assert store.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key="old", owner="original")
        assert store.clear_end_preparation(scope=scope, dedup_key="old", owner="original")
        routing.publish_active_with_previous(
            tmp_path, bind="127.0.0.1", port=41002, pid=successor,
            process_start_time=str(successor), demote_existing=True,
        )
        with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
            store.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key="late", owner="original")
        with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
            store.acquire(scope=scope, dedup_key="new", kind="end-stop")
        with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
            store.fail(scope=scope, dedup_key="late", error="old writer")
        late = store.get(scope=scope, dedup_key="late")
        assert late is not None and late.result is None


def test_overlapping_writer_recovers_an_attempt_without_let_old_writer_advance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd import diagnostics, routing

    who = os.getpid()
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    routing.publish_active(tmp_path, bind="127.0.0.1", port=41001, pid=who)
    scope, alternate = "session:fixture", "unkeyed-end:fixture"
    with OperationStore(tmp_path / "core_v2.db") as old, OperationStore(tmp_path / "core_v2.db") as successor:
        old.end_writer_route = successor.end_writer_route = tmp_path
        old.end_writer_port, successor.end_writer_port = 41001, 41002
        old.acquire(scope=scope, dedup_key="old", kind="end-stop")
        assert old.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key="old", owner="prior")
        old.set_end_stop_attempted(scope=scope, dedup_key="old", registration={"launch_id": "original"}, owner="prior")
        attempted = old.get(scope=scope, dedup_key="old")
        assert attempted is not None and attempted.result is not None
        routing.publish_active_with_previous(tmp_path, bind="127.0.0.1", port=41002, pid=who, demote_existing=True)

        with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
            old.complete_end_stop(scope=scope, dedup_key="old", result={}, owner="prior")
        with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
            old.set_end_stop_attempted(scope=scope, dedup_key="old", registration=None, owner="prior")
        successor.acquire(scope=alternate, dedup_key="competing", kind="end-stop")
        assert not successor.reserve_end_preparation(
            scope=alternate, alternate=scope, dedup_key="competing", owner="next",
        )
        assert successor.get(scope=scope, dedup_key="old") == attempted
        assert successor.complete_end_stop(
            scope=scope, dedup_key="old", result={"state": "stopped"}, expected=attempted.result,
        )
        assert not successor.complete_end_stop(
            scope=scope, dedup_key="old", result={"state": "stopped"}, expected=attempted.result,
        )


def test_acquire_complete_and_idempotent_replay(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.db"
    with OperationStore(db_path) as store:
        first = store.acquire(
            scope="sess-1",
            dedup_key="msg-1",
            kind="submit_prompt",
            payload={"text": "hello", "seq": 1},
            now=100.0,
        )
        assert first.acquired is True
        assert first.record.status is OperationStatus.PENDING
        assert first.record.payload_hash == payload_hash({"seq": 1, "text": "hello"})

        completed = store.complete(
            scope="sess-1",
            dedup_key="msg-1",
            result={"turn_id": "t-42"},
            now=101.0,
        )
        assert completed.status is OperationStatus.SUCCEEDED
        assert completed.result == {"turn_id": "t-42"}

        replay = store.acquire(
            scope="sess-1",
            dedup_key="msg-1",
            kind="submit_prompt",
            payload={"seq": 1, "text": "hello"},
            now=102.0,
        )
        assert replay.acquired is False
        assert replay.record.status is OperationStatus.SUCCEEDED
        assert replay.record.result == {"turn_id": "t-42"}


def test_waiting_for_sqlite_never_owns_the_publication_lock(tmp_path: Path) -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from zdd import routing

    path = tmp_path / "core_v2.db"
    scope, key = "session:fixture", "stop-key"
    entered = threading.Event()
    with OperationStore(path) as old, closing(sqlite3.connect(path, isolation_level=None)) as unrelated:
        old.end_writer_route, old.end_writer_port = tmp_path, 41001
        routing.publish_active(tmp_path, bind="127.0.0.1", port=41001, pid=os.getpid())
        old.acquire(scope=scope, dedup_key=key, kind="end-stop")
        assert old.reserve_end_preparation(scope=scope, alternate="unkeyed-end:fixture", dedup_key=key, owner="old")
        old._conn.set_trace_callback(lambda sql: entered.set() if sql == "BEGIN IMMEDIATE" else None)
        with ThreadPoolExecutor(max_workers=1) as pool:
            unrelated.execute("BEGIN IMMEDIATE")
            try:
                pending = pool.submit(
                    old.set_end_stop_attempted, scope=scope, dedup_key=key,
                    registration={"launch_id": "original"}, owner="old",
                )
                assert entered.wait(1)
                endpoint, _ = routing.publish_active_with_previous_guarded(
                    tmp_path, bind="127.0.0.1", port=41002, pid=os.getpid(), require_expected_active=False,
                    lock_deadline=time.monotonic(),
                )
                assert endpoint.port == 41002
            finally:
                unrelated.rollback()
            with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
                pending.result(timeout=2)
        receipt = old.get(scope=scope, dedup_key=key)
        assert receipt is not None and receipt.result is not None and "attempted" not in receipt.result


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID namespace replacement")
def test_reattach_kernel_lease_supersedes_stale_namespace_without_clearing_live_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody
    from agent_bridge.core_v2.reattach_lease import lease_identity, reattach_lease

    scope, alternate = "session:fixture", "unkeyed-end:fixture"
    path = tmp_path / "core_v2.db"
    monkeypatch.setattr(stop_forward_custody, "reattach_owner_absent", lambda _: False)
    with OperationStore(path) as prior, OperationStore(path) as next_writer:
        lease = reattach_lease(path, prior.owner_store_identity, scope)
        assert lease is not None
        next_writer.acquire(scope=scope, dedup_key="next", kind="end-stop")
        with lease:
            assert prior.reserve_reattach_admission(
                scope=scope, alternate=alternate, owner="old-namespace",
                birth={"pidns": "pid:[1]", "lease": lease_identity(lease)},
            )
            assert not next_writer.reserve_end_preparation(
                scope=scope, alternate=alternate, dedup_key="next", owner="successor",
            )
        assert next_writer.reserve_end_preparation(
            scope=scope, alternate=alternate, dedup_key="next", owner="successor",
        )
        assert next_writer.read_reattach_admission(scope) is None


def test_payload_or_kind_conflict_raises(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.db"
    with OperationStore(db_path) as store:
        store.acquire(scope="sess-1", dedup_key="k1", kind="submit_prompt", payload={"text": "a"})

        with pytest.raises(OperationConflictError) as exc_payload:
            store.acquire(scope="sess-1", dedup_key="k1", kind="submit_prompt", payload={"text": "b"})
        assert exc_payload.value.dedup_key == "k1"

        with pytest.raises(OperationConflictError) as exc_kind:
            store.acquire(scope="sess-1", dedup_key="k1", kind="stop_session", payload={"text": "a"})
        assert exc_kind.value.existing_kind == "submit_prompt"
        assert exc_kind.value.requested_kind == "stop_session"


def test_end_attempt_witness_syncs_before_returning_and_restores_prior_mode(tmp_path: Path) -> None:
    scope, key = "session:exact", "end"
    with OperationStore(tmp_path / "ops.db") as store:
        store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={})
        statements: list[str] = []
        store._conn.set_trace_callback(statements.append)
        store.set_end_stop_attempted(scope=scope, dedup_key=key, registration={"host_pid": 1234})
        assert statements[1] == "PRAGMA synchronous=FULL"
        assert statements[2] == "BEGIN IMMEDIATE"
        assert "UPDATE v2_operations" in statements[3]
        assert statements[4:] == ["COMMIT", "PRAGMA synchronous=1"]
        assert store._conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        receipt = store.get(scope=scope, dedup_key=key)
        assert receipt is not None and receipt.status is OperationStatus.PENDING
        assert receipt.result == {"attempted": {"host_pid": 1234}}


def test_end_binding_and_ordinary_stop_reservation_exclude_each_other(tmp_path: Path) -> None:
    scope = "session:exact"
    binding_scope = f"end-target:{scope}"
    with OperationStore(tmp_path / "ops.db") as store:
        store.bind_end_target(scope=binding_scope, dedup_key="end-first", target={"launch_id": "original"})
        with pytest.raises(OperationConflictError):
            store.acquire(scope=scope, dedup_key="end-first", kind="stop", payload={})
        assert store.acquire(scope=scope, dedup_key="end-first", kind="end-stop", payload={"launch_id": "original"}).acquired

        assert store.acquire(scope=scope, dedup_key="stop-first", kind="stop", payload={}).acquired
        with pytest.raises(OperationConflictError):
            store.bind_end_target(scope=binding_scope, dedup_key="stop-first", target={"launch_id": "original"})
        assert store.get(scope=binding_scope, dedup_key="stop-first") is None


def test_end_target_binding_commits_durably_before_any_attempt(tmp_path: Path) -> None:
    scope, key = "end-target:session:fixture", "bound-before-admission"
    path = tmp_path / "ops.db"
    with OperationStore(path) as store:
        statements: list[str] = []
        store._conn.set_trace_callback(statements.append)
        store.bind_end_target(scope=scope, dedup_key=key, target={"launch_id": "original"})
        commit = statements.index("COMMIT")
        assert statements.index("PRAGMA synchronous=FULL") < statements.index("BEGIN IMMEDIATE") < commit
        assert statements.index("PRAGMA synchronous=1") > commit
        assert store._conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    with OperationStore(path) as store:
        retry = store.bind_end_target(scope=scope, dedup_key=key, target={"launch_id": "replacement"})
        assert retry.result == {"launch_id": "original"}


@pytest.mark.asyncio
async def test_exact_preparation_and_dispatch_have_one_durable_owner(tmp_path: Path) -> None:
    path = tmp_path / "ops.db"
    public, internal = "session:exact", "unkeyed-end:exact"
    with OperationStore(path) as first, OperationStore(path) as second:
        for store, scope in ((first, public), (second, internal)):
            store.acquire(scope=scope, dedup_key="key", kind="end-stop", payload={"launch_id": "same"})
        assert first.reserve_reattach_admission(scope=public, alternate=internal, owner="probe", birth={})
        assert not second.reserve_end_preparation(scope=internal, alternate=public, dedup_key="key", owner="second")
        assert first.finish_reattach_admission(scope=public, owner="probe")
        first_won, second_won = await asyncio.gather(
            asyncio.to_thread(
                first.reserve_end_preparation,
                scope=public, alternate=internal, dedup_key="key", owner="first",
            ),
            asyncio.to_thread(
                second.reserve_end_preparation,
                scope=internal, alternate=public, dedup_key="key", owner="second",
            ),
        )
        assert int(first_won) + int(second_won) == 1
        assert not second.reserve_reattach_admission(scope=public, alternate=internal, owner="probe", birth={})
        scope, owner = (public, "first") if first_won else (internal, "second")
        other = "second" if first_won else "first"
        assert first.retain_end_forward(scope=scope, dedup_key="key", owner=owner, forward=None)
        assert not second.transfer_unsent_end_preparation(
            scope=scope, dedup_key="key", owner=owner, replacement=other,
            expected={"preparing": owner, "preparer": None},
        )
        registration = {"launch_id": "same"}
        with pytest.raises(RuntimeError, match="receipt changed"):
            second.set_end_stop_attempted(
                scope=scope, dedup_key="key", registration=registration, owner=other,
            )
        first.set_end_stop_attempted(
            scope=scope, dedup_key="key", registration=registration, owner=owner,
        )
        with pytest.raises(RuntimeError, match="receipt changed"):
            second.set_end_stop_attempted(scope=scope, dedup_key="key", registration=None, owner=other)
        assert not second.clear_end_preparation(scope=scope, dedup_key="key", owner=owner)
        receipt = first.get(scope=scope, dedup_key="key")
        assert receipt is not None and receipt.result is not None
        assert receipt.result["attempted"] == registration


def test_stale_exact_terminal_writer_cannot_erase_a_new_owner(tmp_path: Path) -> None:
    path = tmp_path / "ops.db"
    scope, alternate, key = "session:exact", "unkeyed-end:exact", "key"
    with OperationStore(path) as old, OperationStore(path) as new:
        old.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": "original"})
        assert old.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="old")
        assert old.clear_end_preparation(scope=scope, dedup_key=key, owner="old")
        assert new.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="new")
        new.set_end_stop_attempted(scope=scope, dedup_key=key, registration={"host_pid": 1234}, owner="new")
        with pytest.raises(RuntimeError, match="receipt changed"):
            old.fail(scope=scope, dedup_key=key, error="late refusal")
        assert not old.complete_end_stop(scope=scope, dedup_key=key, result={}, owner="old")
        record = new.get(scope=scope, dedup_key=key)
        assert record is not None and record.status is OperationStatus.PENDING
        assert record.result is not None and record.result["attempted"] == {"host_pid": 1234}
        assert new.complete_end_stop(scope=scope, dedup_key=key, result={"stopped": True}, owner="new")


@pytest.mark.parametrize("release", ["first-statement-fails", "write-fails", "dead-owner"])
def test_reattach_admission_never_strands_a_later_exact_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: str,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody

    path = tmp_path / "ops.db"
    scope, alternate, key = "session:exact", "unkeyed-end:exact", "key"
    birth: dict[str, object] = {"fixture": "predecessor"}
    with OperationStore(path) as old, OperationStore(path) as new:
        old.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": "original"})
        assert old.reserve_reattach_admission(scope=scope, alternate=alternate, owner="probe", birth=birth)
        assert not new.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="stop")
        if release == "first-statement-fails":
            old._conn.set_authorizer(lambda *_: sqlite3.SQLITE_DENY)
            try:
                with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                    old.finish_reattach_admission(scope=scope, owner="probe")
            finally:
                old._conn.set_authorizer(None)
        elif release == "write-fails":
            def refuse_clear(*_args: Any, **_kwargs: Any) -> bool:
                raise sqlite3.OperationalError("fixture: release temporarily unavailable")

            with monkeypatch.context() as patch:
                patch.setattr(old, "_write_end_result", refuse_clear)
                with pytest.raises(sqlite3.OperationalError, match="release temporarily unavailable"):
                    old.finish_reattach_admission(scope=scope, owner="probe")
        if release != "dead-owner":
            assert not old.finish_reattach_admission(scope=scope, owner="not-the-probe")
            assert old.read_reattach_admission(scope) == ("probe", birth)
            assert not new.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="stop")
            assert old.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="stop")
        else:
            monkeypatch.setattr(stop_forward_custody, "stop_preparer_absent", lambda item: item == birth)
            assert new.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="stop")
        assert new.read_reattach_admission(scope) is None


def test_bulk_end_scan_excludes_other_stops_and_nonmatching_keys(tmp_path: Path) -> None:
    with OperationStore(tmp_path / "ops.db") as store:
        for scope, kind in (("ready", "end-stop"), ("wrong-kind", "stop"), ("pending", "end-stop"), ("wrong-key", "end-stop")):
            store.acquire(scope=scope, dedup_key="old-end", kind=kind, payload={})
            if scope != "pending":
                store.complete(scope=scope, dedup_key="old-end", result={})
        store.acquire(scope="attempted", dedup_key="old-end", kind="end-stop", payload={})
        store.set_end_stop_attempted(scope="attempted", dedup_key="old-end", registration={"host_pid": 1234})
        assert store.recoverable_end_keys({
            "ready": "old-end", "wrong-kind": "old-end", "pending": "old-end", "wrong-key": "new-end", "attempted": "old-end",
        }) == {"ready", "attempted"}


def test_failed_operation_replay_and_explicit_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.db"
    with OperationStore(db_path) as store:
        store.acquire(scope="target:wt-1", dedup_key="launch-1", kind="ensure_session", payload={"repo": "r"}, now=10.0)
        failed = store.fail(scope="target:wt-1", dedup_key="launch-1", error="ssh timeout", now=11.0)
        assert failed.status is OperationStatus.FAILED
        assert failed.error == "ssh timeout"

        # Default acquire returns cached failure without re-executing.
        replay = store.acquire(
            scope="target:wt-1", dedup_key="launch-1", kind="ensure_session", payload={"repo": "r"}, now=12.0
        )
        assert replay.acquired is False
        assert replay.record.status is OperationStatus.FAILED

        # Explicit retry_failed transitions back to PENDING and grants acquisition.
        retried = store.acquire(
            scope="target:wt-1",
            dedup_key="launch-1",
            kind="ensure_session",
            payload={"repo": "r"},
            retry_failed=True,
            now=13.0,
        )
        assert retried.acquired is True
        assert retried.record.status is OperationStatus.PENDING
        assert retried.record.error is None


def test_prune_removes_old_terminal_records_and_keeps_pending(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.db"
    with OperationStore(db_path) as store:
        store.acquire(scope="s", dedup_key="pending-old", kind="k", payload=1, now=10.0)
        store.acquire(scope="s", dedup_key="done-old", kind="k", payload=2, now=10.0)
        store.complete(scope="s", dedup_key="done-old", result={"ok": True}, now=15.0)
        store.acquire(scope="s", dedup_key="done-fresh", kind="k", payload=3, now=95.0)
        store.complete(scope="s", dedup_key="done-fresh", result={"ok": True}, now=96.0)

        removed = store.prune(older_than_seconds=50.0, now=100.0)
        assert removed == 1
        assert store.get(scope="s", dedup_key="done-old") is None
        assert store.get(scope="s", dedup_key="pending-old") is not None
        assert store.get(scope="s", dedup_key="done-fresh") is not None


def test_cross_instance_single_winner_acquisition(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.db"
    with OperationStore(db_path) as store_a, OperationStore(db_path) as store_b:
        first = store_a.acquire(scope="s", dedup_key="shared", kind="create", payload={"x": 1})
        second = store_b.acquire(scope="s", dedup_key="shared", kind="create", payload={"x": 1})
        assert first.acquired is True
        assert second.acquired is False
        assert second.record.status is OperationStatus.PENDING


def test_async_coordinator_converges_concurrent_duplicates(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def work() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"session_id": "s-99"}

        with OperationStore(db_path) as store:
            coord = AsyncOperationCoordinator(store)
            t1 = asyncio.create_task(
                coord.run(scope="target:a", dedup_key="k1", kind="ensure", payload={"t": "a"}, fn=work)
            )
            await started.wait()
            t2 = asyncio.create_task(
                coord.run(scope="target:a", dedup_key="k1", kind="ensure", payload={"t": "a"}, fn=work)
            )
            await asyncio.sleep(0.02)
            release.set()

            r1, r2 = await asyncio.gather(t1, t2)
            assert calls == 1
            assert r1.executed is True
            assert r2.executed is False
            assert r1.record.status is OperationStatus.SUCCEEDED
            assert r2.record.status is OperationStatus.SUCCEEDED
            assert r1.record.result == {"session_id": "s-99"}
            assert r2.record.result == {"session_id": "s-99"}
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_records_exception_as_failed_for_all_waiters(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        started = asyncio.Event()
        release = asyncio.Event()

        async def broken() -> dict[str, Any]:
            started.set()
            await release.wait()
            raise RuntimeError("host unreachable")

        with OperationStore(db_path) as store:
            coord = AsyncOperationCoordinator(store)
            t1 = asyncio.create_task(
                coord.run(scope="s", dedup_key="k-fail", kind="submit", payload={"p": 1}, fn=broken)
            )
            await started.wait()
            t2 = asyncio.create_task(
                coord.run(scope="s", dedup_key="k-fail", kind="submit", payload={"p": 1}, fn=broken)
            )
            await asyncio.sleep(0.02)
            release.set()

            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.record.status is OperationStatus.FAILED
            assert r2.record.status is OperationStatus.FAILED
            assert r1.record.error == "RuntimeError: host unreachable"
            assert r2.record.error == "RuntimeError: host unreachable"
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_returns_stale_pending_from_prior_process_without_reexecuting(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        with OperationStore(db_path) as prior_store:
            prior_store.acquire(scope="s", dedup_key="k-crash", kind="submit", payload={"p": 1})

        calls = 0

        async def work() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"ok": True}

        with OperationStore(db_path) as store:
            coord = AsyncOperationCoordinator(store)
            res = await coord.run(scope="s", dedup_key="k-crash", kind="submit", payload={"p": 1}, fn=work)
            assert calls == 0
            assert res.executed is False
            assert res.record.status is OperationStatus.PENDING
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_simultaneous_burst_and_waiter_cancellation(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        calls = 0
        release = asyncio.Event()

        async def work() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            await release.wait()
            return {"converged": True}

        with OperationStore(db_path) as store:
            coord = AsyncOperationCoordinator(store)
            waiters = [
                asyncio.create_task(
                    coord.run(scope="s", dedup_key="burst", kind="ensure", payload={"x": 1}, fn=work)
                )
                for _ in range(8)
            ]
            await asyncio.sleep(0.03)
            # Cancelling one waiter does not abort the shared operation for the other waiters.
            waiters[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiters[0]

            release.set()
            results = await asyncio.gather(*waiters[1:])
            assert calls == 1
            assert all(r.record.status is OperationStatus.SUCCEEDED for r in results)
            assert all(r.record.result == {"converged": True} for r in results)
            assert sum(1 for r in results if r.executed) <= 1
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_cancel_during_blocked_acquire_still_executes(tmp_path: Path) -> None:
    import threading

    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        entered_acquire = threading.Event()
        release_acquire = threading.Event()
        ran = asyncio.Event()

        with OperationStore(db_path) as store:
            original_acquire = store.acquire

            def slow_acquire(**kwargs: Any) -> Any:
                if kwargs.get("dedup_key") == "cancel-mid-acquire":
                    entered_acquire.set()
                    release_acquire.wait(timeout=5.0)
                return original_acquire(**kwargs)

            store.acquire = slow_acquire  # type: ignore[method-assign]
            coord = AsyncOperationCoordinator(store)

            async def work() -> dict[str, Any]:
                ran.set()
                return {"done": True}

            caller = asyncio.create_task(
                coord.run(scope="s", dedup_key="cancel-mid-acquire", kind="submit", payload={"p": 1}, fn=work)
            )
            await asyncio.to_thread(entered_acquire.wait, 5.0)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller

            # Unblock SQLite acquisition; coordinator must still register & complete work.
            release_acquire.set()
            await asyncio.wait_for(ran.wait(), timeout=5.0)

            store.acquire = original_acquire  # type: ignore[method-assign]
            replay = await coord.run(
                scope="s", dedup_key="cancel-mid-acquire", kind="submit", payload={"p": 1}, fn=work
            )
            assert replay.executed is False
            assert replay.record.status is OperationStatus.SUCCEEDED
            assert replay.record.result == {"done": True}
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_old_failed_callback_does_not_evict_retry_task(tmp_path: Path) -> None:
    import threading

    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        fail_committed = threading.Event()
        release_fail_return = threading.Event()
        retry_started = asyncio.Event()
        release_retry = asyncio.Event()
        attempt = 0

        async def work() -> dict[str, Any]:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise RuntimeError("boom")
            retry_started.set()
            await release_retry.wait()
            return {"attempt": 2}

        with OperationStore(db_path) as store:
            original_fail = store.fail

            def slow_fail(**kwargs: Any) -> Any:
                rec = original_fail(**kwargs)
                fail_committed.set()
                release_fail_return.wait(timeout=5.0)
                return rec

            store.fail = slow_fail  # type: ignore[method-assign]
            coord = AsyncOperationCoordinator(store)

            first_caller = asyncio.create_task(
                coord.run(scope="s", dedup_key="retry-race", kind="submit", payload={"a": 1}, fn=work)
            )
            await asyncio.to_thread(fail_committed.wait, 5.0)

            # Retry begins after FAILED committed to SQLite, while old task is still returning.
            key = ("s", "retry-race")
            retry_caller = asyncio.create_task(
                coord.run(
                    scope="s",
                    dedup_key="retry-race",
                    kind="submit",
                    payload={"a": 1},
                    fn=work,
                    retry_failed=True,
                )
            )
            await asyncio.wait_for(retry_started.wait(), timeout=5.0)
            live_retry_task = coord._in_flight[key]

            # Let the old failed task finish and run its real done callback.
            release_fail_return.set()
            first_res = await first_caller
            assert first_res.record.status is OperationStatus.FAILED
            await asyncio.sleep(0)

            # The old callback must NOT have evicted the live retry task.
            assert coord._in_flight.get(key) is live_retry_task

            # Concurrent duplicate still converges on the live retry task.
            dup_caller = asyncio.create_task(
                coord.run(scope="s", dedup_key="retry-race", kind="submit", payload={"a": 1}, fn=work)
            )
            await asyncio.sleep(0.02)
            release_retry.set()
            r_retry, r_dup = await asyncio.gather(retry_caller, dup_caller)
            assert r_retry.record.status is OperationStatus.SUCCEEDED
            assert r_dup.record.status is OperationStatus.SUCCEEDED
            assert r_dup.executed is False
            assert r_dup.record.result == {"attempt": 2}
            store.fail = original_fail  # type: ignore[method-assign]
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_reclaims_register_locks_on_all_exit_paths(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        with OperationStore(db_path) as store:
            store.acquire(scope="s", dedup_key="prior-pending", kind="k", payload=1)
            store.acquire(scope="s", dedup_key="already-done", kind="k", payload=2)
            store.complete(scope="s", dedup_key="already-done", result={"ok": True})

            coord = AsyncOperationCoordinator(store)

            async def noop() -> dict[str, Any]:
                return {"ok": True}

            await coord.run(scope="s", dedup_key="prior-pending", kind="k", payload=1, fn=noop)
            await coord.run(scope="s", dedup_key="already-done", kind="k", payload=2, fn=noop)
            with pytest.raises(OperationConflictError):
                await coord.run(scope="s", dedup_key="already-done", kind="k", payload=999, fn=noop)

            assert coord._register_locks == {}
            await coord.shutdown()

    asyncio.run(_run())


def test_async_coordinator_shutdown_drains_blocked_store_workers_before_close(tmp_path: Path) -> None:
    import threading

    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        entered_complete = threading.Event()
        release_complete = threading.Event()

        store = OperationStore(db_path)
        original_complete = store.complete

        def slow_complete(**kwargs: Any) -> Any:
            entered_complete.set()
            release_complete.wait(timeout=5.0)
            return original_complete(**kwargs)

        store.complete = slow_complete  # type: ignore[method-assign]
        coord = AsyncOperationCoordinator(store)

        async def work() -> dict[str, Any]:
            return {"persisted": True}

        caller = asyncio.create_task(
            coord.run(scope="s", dedup_key="drain-me", kind="submit", payload={"p": 1}, fn=work)
        )
        await asyncio.to_thread(entered_complete.wait, 5.0)

        shutdown_task = asyncio.create_task(coord.shutdown())
        await asyncio.sleep(0.02)
        # Shutdown must wait for the in-flight storage worker before returning.
        assert not shutdown_task.done()

        release_complete.set()
        await asyncio.wait_for(shutdown_task, timeout=5.0)
        with pytest.raises(asyncio.CancelledError):
            await caller

        store.complete = original_complete  # type: ignore[method-assign]
        store.close()

        # Re-open DB to verify the completed result was persisted cleanly without closed-DB errors.
        with OperationStore(db_path) as check_store:
            rec = check_store.get(scope="s", dedup_key="drain-me")
            assert rec is not None
            assert rec.status is OperationStatus.SUCCEEDED
            assert rec.result == {"persisted": True}

    asyncio.run(_run())


def test_async_coordinator_cancelled_then_retried_shutdown_still_drains_worker(tmp_path: Path) -> None:
    import threading

    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        entered_complete = threading.Event()
        release_complete = threading.Event()

        store = OperationStore(db_path)
        original_complete = store.complete

        def slow_complete(**kwargs: Any) -> Any:
            entered_complete.set()
            release_complete.wait(timeout=5.0)
            return original_complete(**kwargs)

        store.complete = slow_complete  # type: ignore[method-assign]
        coord = AsyncOperationCoordinator(store)

        async def work() -> dict[str, Any]:
            return {"retried_drain": True}

        caller = asyncio.create_task(
            coord.run(scope="s", dedup_key="cancel-shutdown", kind="submit", payload={"p": 1}, fn=work)
        )
        await asyncio.to_thread(entered_complete.wait, 5.0)

        # First shutdown attempt is cancelled while the SQLite worker is still blocked.
        first_shutdown = asyncio.create_task(coord.shutdown())
        await asyncio.sleep(0.02)
        first_shutdown.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_shutdown

        # A retried shutdown must still wait for the blocked SQLite worker before returning.
        second_shutdown = asyncio.create_task(coord.shutdown())
        await asyncio.sleep(0.02)
        assert not second_shutdown.done()

        release_complete.set()
        await asyncio.wait_for(second_shutdown, timeout=5.0)
        with pytest.raises(asyncio.CancelledError):
            await caller

        store.complete = original_complete  # type: ignore[method-assign]
        store.close()

        with OperationStore(db_path) as check_store:
            rec = check_store.get(scope="s", dedup_key="cancel-shutdown")
            assert rec is not None
            assert rec.status is OperationStatus.SUCCEEDED
            assert rec.result == {"retried_drain": True}

    asyncio.run(_run())


def test_async_coordinator_rejects_new_run_once_shutdown_begins(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        started = asyncio.Event()
        release = asyncio.Event()
        late_calls = 0

        async def slow_work() -> dict[str, Any]:
            started.set()
            await release.wait()
            return {"ok": True}

        async def late_work() -> dict[str, Any]:
            nonlocal late_calls
            late_calls += 1
            return {"late": True}

        with OperationStore(db_path) as store:
            coord = AsyncOperationCoordinator(store)
            first = asyncio.create_task(
                coord.run(scope="s", dedup_key="first", kind="submit", payload=1, fn=slow_work)
            )
            await started.wait()

            shutdown_task = asyncio.create_task(coord.shutdown())
            await asyncio.sleep(0)
            with pytest.raises(RuntimeError, match="shutting down"):
                await coord.run(scope="s", dedup_key="late", kind="submit", payload=2, fn=late_work)

            await shutdown_task
            with pytest.raises(asyncio.CancelledError):
                await first
            assert late_calls == 0

    asyncio.run(_run())


def test_async_coordinator_duplicate_receives_completed_record_when_task_finishes_mid_acquire(
    tmp_path: Path,
) -> None:
    import threading

    async def _run() -> None:
        db_path = tmp_path / "ops.db"
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        dup_read_pending = threading.Event()
        release_dup_acquire = threading.Event()

        async def work() -> dict[str, Any]:
            first_started.set()
            await release_first.wait()
            return {"turn_id": "t-99"}

        with OperationStore(db_path) as store:
            original_acquire = store.acquire
            acquire_count = 0

            def staged_acquire(**kwargs: Any) -> Any:
                nonlocal acquire_count
                res = original_acquire(**kwargs)
                acquire_count += 1
                if acquire_count == 2:
                    assert res.acquired is False
                    assert res.record.status is OperationStatus.PENDING
                    dup_read_pending.set()
                    release_dup_acquire.wait(timeout=5.0)
                return res

            store.acquire = staged_acquire  # type: ignore[method-assign]
            coord = AsyncOperationCoordinator(store)

            first = asyncio.create_task(
                coord.run(scope="s", dedup_key="race-done", kind="submit", payload={"x": 1}, fn=work)
            )
            await first_started.wait()

            dup = asyncio.create_task(
                coord.run(scope="s", dedup_key="race-done", kind="submit", payload={"x": 1}, fn=work)
            )
            await asyncio.to_thread(dup_read_pending.wait, 5.0)

            # Complete the first task and let its cleanup callback run BEFORE dup's acquire returns.
            release_first.set()
            r1 = await first
            assert r1.record.status is OperationStatus.SUCCEEDED
            await asyncio.sleep(0)
            assert ("s", "race-done") not in coord._in_flight

            release_dup_acquire.set()
            r2 = await dup
            assert r2.executed is False
            assert r2.record.status is OperationStatus.SUCCEEDED
            assert r2.record.result == {"turn_id": "t-99"}

            store.acquire = original_acquire  # type: ignore[method-assign]
            await coord.shutdown()

    asyncio.run(_run())
