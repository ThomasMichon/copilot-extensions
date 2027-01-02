"""Deadline and retained-outcome controls without starting daemon instances."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from agent_procutil import _daemon_instance_store as store
from agent_procutil import _daemon_instance_clock as lease_clock
from agent_procutil import _daemon_instance_identity as identity
from agent_procutil import daemon_broker as broker
from agent_procutil.daemon_instances import DaemonInstanceReceipt, InstanceCleanupResult, TEST_CONTEXT_ENV


@pytest.mark.parametrize(("same_birth", "error_code", "signals", "failed_wait"), [
    pytest.param(True, 5, True, None, id="access-denied-then-exit"),
    pytest.param(True, 5, False, None, id="access-denied-unconfirmed"),
    pytest.param(True, 1314, False, None, id="different-permission-error"),
    pytest.param(True, 5, False, 2, id="access-denied-before-termination"),
    pytest.param(True, 5, False, 3, id="failed-poll-after-termination"),
    pytest.param(True, 5, False, 4, id="failed-bounded-wait-after-termination"),
    pytest.param(False, 5, False, None, id="reused-pid"),
])
def test_windows_daemon_stop_settles_only_with_exit_on_the_pinned_handle(
    monkeypatch: pytest.MonkeyPatch, same_birth: bool, error_code: int, signals: bool, failed_wait: int | None,
) -> None:
    pid, handle = 731, 42
    last_error = 0
    exited = False
    waits: list[tuple[int, int]] = []
    failure = PermissionError("native terminate failed")
    setattr(failure, "winerror", error_code)
    observation_error = OSError("observation failed")

    def terminate(native_handle: int, _exit_code: int) -> bool:
        nonlocal last_error
        assert native_handle == handle
        last_error = error_code
        return False

    def wait(native_handle: int, milliseconds: int) -> int:
        nonlocal exited, last_error
        waits.append((native_handle, milliseconds))
        if len(waits) == failed_wait:
            last_error = error_code if failed_wait == 2 else 6
            return 0xFFFFFFFF  # WAIT_FAILED
        last_error = 0
        exited |= bool(milliseconds and signals)
        return 0 if exited else broker._WAIT_TIMEOUT

    def win_error(code: int) -> OSError:
        assert code in {error_code, 6}
        return failure if code == error_code else observation_error

    kernel = Mock(OpenProcess=Mock(return_value=handle), CloseHandle=Mock(return_value=True),
                  TerminateProcess=Mock(side_effect=terminate), WaitForSingleObject=wait)
    monkeypatch.setattr(broker, "_kernel32", lambda: kernel)
    monkeypatch.setattr(broker, "_windows_ctypes", SimpleNamespace(
        WinError=win_error, get_last_error=lambda: last_error,
    ))
    monkeypatch.setattr(identity, "os", SimpleNamespace(name="nt", getpid=lambda: 1))
    monkeypatch.setattr(identity, "_windows_birth", lambda _: "expected" if same_birth else "other")
    monkeypatch.setattr(broker, "monotonic", Mock(side_effect=[10.0, 11.0]), raising=False)

    if not same_birth:
        assert identity.stop_identity(pid, "expected", timeout=3) is False
    elif signals:
        assert identity.stop_identity(pid, "expected", timeout=3) is True
    else:
        with pytest.raises(PermissionError) as exc:
            identity.stop_identity(pid, "expected", timeout=3)
        assert exc.value is failure
        assert exc.value.__cause__ is (observation_error if failed_wait in (3, 4) else None)

    assert all(native_handle == handle for native_handle, _ in waits)
    issued_stop = same_birth and failed_wait != 2
    assert [ms for _, ms in waits if ms] == ([2000] if issued_stop and error_code == 5 and failed_wait != 3 else [])
    if issued_stop:
        kernel.TerminateProcess.assert_called_once_with(handle, 1)
    else:
        kernel.TerminateProcess.assert_not_called()
    kernel.OpenProcess.assert_called_once_with(broker._PROCESS_ACCESS, False, pid)
    kernel.CloseHandle.assert_called_once_with(handle)


def test_public_exact_cleanup_preserves_original_deadline_and_runtime_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.daemon_instances import cleanup_instance

    receipt = DaemonInstanceReceipt("a" * 32, tmp_path / "registry")
    outcome = InstanceCleanupResult(receipt.instance_id, "held", "fixture")
    calls: list[tuple[DaemonInstanceReceipt, dict[str, Any]]] = []

    def cleanup(original: DaemonInstanceReceipt, **options: Any) -> InstanceCleanupResult:
        calls.append((original, options))
        return outcome

    monkeypatch.setattr(store, "cleanup", cleanup)
    assert cleanup_instance(
        receipt, terminate=False, deadline=30, runtime_root=tmp_path,
    ) is outcome
    assert calls == [(receipt, {
        "terminate": False, "deadline": 30, "runtime_root": tmp_path,
    })]


def test_expired_lifecycle_lock_never_creates_or_deletes_inventory_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 30)
    path = tmp_path / "owned.lock"
    with pytest.raises(TimeoutError, match="original"):
        with store._file_lock(path, deadline=30):
            pytest.fail("an expired original bound must not acquire inventory custody")
    assert not path.exists()


def test_local_lock_acquisition_consumes_only_remaining_original_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [20.0]
    calls: list[dict[str, Any] | str] = []

    class Guard:
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            calls.append({"timeout": timeout})
            now[0] = 30
            return True

        def release(self) -> None:
            calls.append("released")

    monkeypatch.setattr(store, "_monotonic_clock", lambda: now[0])
    with pytest.raises(TimeoutError):
        with store._local_custody(Guard(), deadline=30):
            pytest.fail("lock acquisition cannot replenish an expired deadline")
    assert calls == [{"timeout": 10.0}, "released"]


def test_cleanup_overrun_retains_the_record_and_reports_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    now = [20.0]
    receipt = DaemonInstanceReceipt("a" * 32, tmp_path)
    path = receipt.record_path
    path.write_bytes(b"retained fixture record")

    @contextmanager
    def locked(_receipt: DaemonInstanceReceipt, **kwargs: Any) -> Iterator[Path]:
        assert kwargs == {"deadline": 30}
        yield path

    def observed(_pid: int, _birth: str) -> str:
        now[0] = 30
        return "dead"

    monkeypatch.setattr(store, "_monotonic_clock", lambda: now[0])
    monkeypatch.setattr(store, "_locked", locked)
    monkeypatch.setattr(store, "identity_state", observed)
    monkeypatch.setattr(store, "_read", lambda _path: {
        "state": "finished", "pid": "99", "birth": "fixture",
        "lifecycle": "finite-worker", "purpose": "production",
    })
    result = store.cleanup(receipt, deadline=30)
    assert result.status == "held" and result.reason == "TimeoutError"
    assert path.read_bytes() == b"retained fixture record"
    failure = next(record for record in caplog.records if "cleanup failed" in record.message)
    assert receipt.instance_id in failure.message
    assert failure.exc_info is not None and failure.exc_info[0] is TimeoutError


def test_lifecycle_exposes_held_cleanup_without_retrying_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def fixture_owner(path: Path) -> None:
        assert path.is_relative_to(tmp_path)

    if os.name == "nt":
        from agent_procutil import _daemon_instance_owner as owner

        monkeypatch.setattr(owner, "assert_path_owner", fixture_owner)
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 20)
    monkeypatch.setattr(store, "_root", lambda path, *, create: path)
    monkeypatch.setattr(store, "birth_identity", lambda _pid: "fixture")
    monkeypatch.setattr(store, "_ensure_monitor", lambda: None)
    monkeypatch.setattr(store, "_owners", {})
    monkeypatch.setattr(store, "_guards", {})
    monkeypatch.setattr(store, "_monitor", None)
    monkeypatch.setattr(lease_clock, "bounds", lambda _record: (100, 200))
    record = {"instance_id": "a" * 32}
    calls: list[tuple[DaemonInstanceReceipt, dict[str, Any]]] = []

    @contextmanager
    def locked(receipt: DaemonInstanceReceipt, **kwargs: Any) -> Iterator[Path]:
        assert kwargs == {"wait_seconds": 1, "deadline": 30}
        yield receipt.record_path

    def cleanup(receipt: DaemonInstanceReceipt, **kwargs: Any) -> InstanceCleanupResult:
        calls.append((receipt, kwargs))
        return InstanceCleanupResult(receipt.instance_id, "held", "unconfirmed")

    monkeypatch.setattr(store, "inspect", lambda _root: [record])
    monkeypatch.setattr(store, "_locked", locked)
    monkeypatch.setattr(store, "_read", lambda _path: {
        "deadline": "100", "state": "bound", "pid": "99", "runtime_root": str(tmp_path),
    })
    writes: list[dict[str, Any]] = []
    monkeypatch.setattr(store, "_write", lambda *_args, **kwargs: writes.append(kwargs))
    monkeypatch.setattr(store, "cleanup", cleanup)
    outcomes: list[InstanceCleanupResult] = []
    with store.test_lifecycle(
        "fixture", tmp_path / "registry", "unattended-test", None,
        deadline=30, cleanup_results=outcomes,
    ) as environment:
        pairs = base64.b64decode(environment[TEST_CONTEXT_ENV]).splitlines()
        context = {
            key.decode(): base64.b64decode(value).decode()
            for key, value in (pair.split(b"\t") for pair in pairs)
        }
        record["run_id"] = context["run_id"]
        assert "qualification_deadline" not in context
    assert len(calls) == 1 and calls[0][1] == {"deadline": 30}
    assert writes == [{"deadline": 30}]
    assert outcomes == [InstanceCleanupResult("a" * 32, "held", "unconfirmed")]
    assert store._owners == {}
    diagnostic = next(item.message for item in caplog.records if "cleanup held" in item.message)
    assert f"state=bound pid=99 runtime={tmp_path}" in diagnostic


def test_expired_owner_cannot_renew_a_qualification_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 30)
    monkeypatch.setattr(store, "_guards", {})
    monkeypatch.setattr(store, "_owners", {"fixture": {"qualification_deadline": 30}})
    monkeypatch.setattr(store, "inspect", lambda _root: pytest.fail("expired owner must not renew"))

    class Done(Exception):
        pass

    class Pause:
        def wait(self, seconds: float) -> None:
            assert seconds == 0.1
            raise Done

    monkeypatch.setattr(store, "_pause", Pause())
    with pytest.raises(Done):
        store._observe_expiry()


def test_monitor_settlement_preserves_other_lifecycle_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 20)
    monkeypatch.setattr(store, "_owners", {"other": {}})
    monkeypatch.setattr(store, "_guards", {})
    monkeypatch.setattr(store, "_monitor", SimpleNamespace(
        join=lambda **_kwargs: pytest.fail("must not join another lifecycle's monitor"),
    ))
    with pytest.raises(RuntimeError, match="other live custody"):
        store._settle_lifecycle_monitor(30)
    assert list(store._owners) == ["other"] and not store._owners["other"]


def test_monitor_wait_has_no_new_relative_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 29)
    monkeypatch.setattr(store, "_owners", {})
    monkeypatch.setattr(store, "_guards", {})
    monkeypatch.setattr(store, "_monitor", SimpleNamespace(
        join=lambda **kwargs: calls.append(kwargs),
        is_alive=lambda: True,
    ))
    with pytest.raises(TimeoutError, match="monitor"):
        store._settle_lifecycle_monitor(30)
    assert calls == [{"timeout": 1}]
