"""Retain exact native exit evidence before graceful lifecycle control."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from zdd import diagnostic_exit, diagnostics, process_exit


class _NativeCall:
    def __init__(self, call: Callable[..., object]) -> None:
        self.call = call

    def __call__(self, *args: object) -> object:
        return self.call(*args)


def _windows_kernel(
    monkeypatch: pytest.MonkeyPatch, *, open_error: int = 0, fallback_error: int = 0,
    query_ok: bool = True, exit_code_ok: bool = True, token: int = 456, exited: bool = False,
    exit_code: int | Callable[[], int] = 259, exit_time: int | Callable[[], int] = 0,
) -> list[tuple[str | int | bool, ...]]:
    import ctypes

    calls: list[tuple[str | int | bool, ...]] = []
    last_error = 5

    def open_process(rights: int, inherit: bool, pid: int) -> int | None:
        nonlocal last_error
        calls.append(("open", rights, inherit, pid))
        last_error = open_error if rights & 0x00100000 else fallback_error
        return None if last_error else 99333

    def query(handle: int, creation: Any, exit_timestamp: Any, *_: object) -> bool:
        nonlocal last_error
        calls.append(("query", handle))
        creation._obj.dwHighDateTime = token >> 32
        creation._obj.dwLowDateTime = token & 0xFFFFFFFF
        timestamp = exit_time() if callable(exit_time) else exit_time
        exit_timestamp._obj.dwHighDateTime = timestamp >> 32
        exit_timestamp._obj.dwLowDateTime = timestamp & 0xFFFFFFFF
        last_error = 5
        return query_ok

    def get_exit_code(handle: int, result: Any) -> bool:
        nonlocal last_error
        calls.append(("exit_code", handle))
        result._obj.value = exit_code() if callable(exit_code) else exit_code
        last_error = 5
        return exit_code_ok

    def wait(handle: int, milliseconds: int) -> int:
        calls.append(("wait", handle, milliseconds))
        return 0 if exited else 0x102

    def close(handle: int) -> bool:
        calls.append(("close", handle))
        return True

    kernel = SimpleNamespace(
        OpenProcess=_NativeCall(open_process),
        GetProcessTimes=_NativeCall(query),
        GetExitCodeProcess=_NativeCall(get_exit_code),
        WaitForSingleObject=_NativeCall(wait),
        CloseHandle=_NativeCall(close),
    )

    def win_error(code: int) -> OSError:
        error = PermissionError(f"native error {code}") if code == 5 else OSError(f"native error {code}")
        setattr(error, "winerror", code)
        return error

    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    if sys.platform != "win32":
        monkeypatch.setattr(ctypes, "WinError", win_error, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error, raising=False)
    return calls


def test_windows_capture_uses_same_query_and_wait_handle_without_signal_rights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _windows_kernel(monkeypatch)
    with process_exit._open_windows(123, "456") as reference:
        assert reference.wait(0) is False
    assert calls == [
        ("open", 0x1000 | 0x00100000, False, 123),
        ("query", 99333), ("wait", 99333, 0), ("wait", 99333, 0), ("close", 99333),
    ]


@pytest.mark.parametrize(
    "options,exception",
    [({"open_error": 5, "fallback_error": 5}, OSError), ({"query_ok": False}, OSError),
     ({"token": 123}, ProcessLookupError), ({"exited": True}, ProcessLookupError)],
)
def test_windows_capture_failure_closes_only_opened_reference(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], exception: type[Exception],
) -> None:
    calls = _windows_kernel(monkeypatch, **options)
    with pytest.raises(exception):
        process_exit._open_windows(123, "456")
    assert [call for call in calls if call[0] == "close"] == (
        [] if options.get("fallback_error") else [("close", 99333)]
    )


def test_windows_inactive_observation_can_capture_matching_exited_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _windows_kernel(monkeypatch, exited=True)
    with process_exit._open_windows(123, "456", allow_exited=True) as reference:
        assert reference.wait(0) is True
    assert calls[0] == ("open", 0x1000 | 0x00100000, False, 123)
    assert calls[-1] == ("close", 99333)


@pytest.mark.parametrize(
    "exit_code,exit_time,expected",
    [(259, 0, False), (259, 1, False), (259, 1 << 32, False), (0, 0, True), (1, 0, True)],
)
def test_windows_original_exit_uses_query_only_when_wait_access_is_denied(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, exit_time: int, expected: bool,
) -> None:
    birth = (1 << 32) + 456
    calls = _windows_kernel(
        monkeypatch, open_error=5, exit_code=exit_code, exit_time=exit_time, token=birth,
    )
    monkeypatch.setattr(process_exit, "sys", SimpleNamespace(platform="win32"))
    assert process_exit.observe_original_exit(123, str(birth)) is expected
    assert calls == [
        ("open", 0x00101000, False, 123), ("open", 0x1000, False, 123),
        ("query", 99333), ("exit_code", 99333), ("close", 99333),
    ]


@pytest.mark.parametrize("will_exit", [False, True])
def test_windows_query_only_reference_polls_until_exit_or_deadline(
    monkeypatch: pytest.MonkeyPatch, will_exit: bool,
) -> None:
    sleeps: list[float] = []
    clock = SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append)
    monkeypatch.setattr(diagnostic_exit, "time", clock)
    monkeypatch.setattr(process_exit, "time", clock)
    calls = _windows_kernel(
        monkeypatch, open_error=5,
        exit_code=lambda: 0 if (will_exit and len(sleeps) >= 2) else 259,
    )
    monkeypatch.setattr(process_exit, "sys", SimpleNamespace(platform="win32"))
    with process_exit.open_process(123, "456") as reference:
        assert not sleeps
        assert reference.wait(0.125) is will_exit
    assert sleeps == pytest.approx([0.05, 0.05] if will_exit else [0.05, 0.05, 0.025])
    assert all(call[0] != "wait" for call in calls)
    assert calls[-1] == ("close", 99333)


def test_windows_query_only_reference_rejects_mismatched_birth(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _windows_kernel(monkeypatch, open_error=5, token=123)
    with pytest.raises(ProcessLookupError, match="identity"):
        process_exit._open_windows(123, "456")
    assert calls[-2:] == [("query", 99333), ("close", 99333)]


def test_windows_access_denied_on_both_opens_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _windows_kernel(monkeypatch, open_error=5, fallback_error=5)
    monkeypatch.setattr(process_exit, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(PermissionError) as failure:
        process_exit.observe_original_exit(123, "456")
    assert getattr(failure.value, "winerror") == 5
    assert calls == [("open", 0x00101000, False, 123), ("open", 0x1000, False, 123)]


@pytest.mark.parametrize("failure", ["query_ok", "exit_code_ok"])
def test_windows_query_only_observation_propagates_native_errors(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    calls = _windows_kernel(
        monkeypatch, open_error=5, query_ok=failure != "query_ok",
        exit_code_ok=failure != "exit_code_ok",
    )
    with pytest.raises(PermissionError):
        process_exit._observe_windows(123, "456")
    assert calls[-1] == ("close", 99333)
    assert diagnostic_exit.pid_alive_windows(123) is True
    assert calls[-1] == ("close", 99333)


@pytest.mark.parametrize(
    "fallback_error,exit_code,exit_time,alive",
    [(0, 259, 0, True), (0, 259, 1, True), (0, 0, 0, False), (87, 259, 0, False), (5, 259, 0, True)],
)
def test_windows_pid_liveness_tries_query_only_on_denial(
    monkeypatch: pytest.MonkeyPatch, fallback_error: int, exit_code: int, exit_time: int, alive: bool,
) -> None:
    calls = _windows_kernel(
        monkeypatch, open_error=5, fallback_error=fallback_error,
        exit_code=exit_code, exit_time=exit_time,
    )
    assert diagnostic_exit.pid_alive_windows(123) is alive
    assert calls[:2] == [("open", 0x00101000, False, 123), ("open", 0x1000, False, 123)]
    if fallback_error:
        assert len(calls) == 2
        if fallback_error == 87:
            assert process_exit._observe_windows(123, "456") is True
    else:
        assert calls[-2:] == [("exit_code", 99333), ("close", 99333)]


@pytest.mark.parametrize(
    "pid,token",
    [(True, "1"), (0, "1"), (-1, "1"), (2**32, "1"), ("1", "1"), (1, None), (1, ""), (1, "x"),
     (1, "\u0661"), (1, "1" * 65)],
)
def test_invalid_identity_refuses_before_native_open(
    monkeypatch: pytest.MonkeyPatch, pid: Any, token: Any,
) -> None:
    monkeypatch.setattr(
        process_exit, "_open_windows",
        lambda *_: pytest.fail("invalid identity must not open a process"),
    )
    monkeypatch.setattr(
        process_exit, "_open_linux",
        lambda *_: pytest.fail("invalid identity must not open a process"),
    )
    with pytest.raises(ValueError, match="identity"):
        process_exit.open_process(pid, token)


@pytest.mark.parametrize("allow_exited", [None, 1, "yes"])
def test_inactive_observation_flag_requires_explicit_boolean(allow_exited: Any) -> None:
    with pytest.raises(ValueError, match="boolean"):
        process_exit.open_process(123, "456", allow_exited=allow_exited)


def test_unsupported_platform_has_no_pid_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_exit, "sys", SimpleNamespace(platform="unsupported"))
    monkeypatch.setattr(
        diagnostics, "process_start_time",
        lambda *_: pytest.fail("unsupported platform must not guess process identity"),
    )
    with pytest.raises(NotImplementedError, match="native"):
        process_exit.open_process(123, "456")


def test_wait_and_close_remain_bound_to_captured_reference() -> None:
    calls: list[tuple[str, float] | tuple[str]] = []

    def wait(timeout: float) -> bool:
        calls.append(("wait", timeout))
        return True

    reference = process_exit.ProcessExitReference(123, "456", wait, lambda: calls.append(("close",)))
    with reference:
        assert reference.wait(0.1) is True
    reference.close()
    first = calls[0]
    assert len(first) == 2 and first[0] == "wait" and 0 <= first[1] <= 0.1
    assert calls[1:] == [("close",)]
    with pytest.raises(RuntimeError, match="closed"):
        reference.wait(0)


def test_wait_never_passes_more_than_the_requested_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # A clock that has not advanced makes `(now + t) - now` round above t
    # (0.10000000000582077 here).
    monkeypatch.setattr(time, "monotonic", lambda: 98765.4321)
    budgets: list[float] = []

    def wait(timeout: float) -> bool:
        budgets.append(timeout)
        return True

    reference = process_exit.ProcessExitReference(123, "456", wait, lambda: None)
    assert reference.wait(0.1) is True
    assert len(budgets) == 1 and 0 <= budgets[0] <= 0.1


@pytest.mark.parametrize("timeout", [-1, 31, True, None, "1", float("inf"), float("nan")])
def test_invalid_wait_budget_never_touches_reference(timeout: Any) -> None:
    with process_exit.ProcessExitReference(
        123, "456", lambda *_: pytest.fail("invalid budget must not wait"), lambda: None,
    ) as reference:
        with pytest.raises(ValueError, match="timeout"):
            reference.wait(timeout)


def test_contended_wait_cannot_extend_callers_budget() -> None:
    entered, release = threading.Event(), threading.Event()

    def wait(_timeout: float) -> bool:
        entered.set()
        assert release.wait(2)
        return True

    reference = process_exit.ProcessExitReference(123, "456", wait, lambda: None)
    worker = threading.Thread(target=lambda: reference.wait(2))
    worker.start()
    try:
        assert entered.wait(1)
        with pytest.raises(TimeoutError, match="busy"):
            reference.wait(0)
    finally:
        release.set()
        worker.join(timeout=3)
        assert not worker.is_alive()
        reference.close()


@pytest.mark.parametrize("operation", ["wait", "close", "__enter__"])
def test_inherited_reference_refuses_before_touching_parent_lock(
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    reference = process_exit.ProcessExitReference(
        123, "456", lambda *_: pytest.fail("inherited reference must not wait"),
        lambda: pytest.fail("inherited reference must not close"),
    )

    class ParentLock:
        def acquire(self, **_: object) -> bool:
            pytest.fail("must not acquire a possibly orphaned inherited lock")

        def __enter__(self) -> None:
            pytest.fail("must not enter a possibly orphaned inherited lock")

        def __exit__(self, *_: object) -> None:
            pass

    monkeypatch.setattr(reference, "_lock", ParentLock())
    parent_pid = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: parent_pid + 1)
    with pytest.raises(RuntimeError, match="another process"):
        getattr(reference, operation)(*([0] if operation == "wait" else []))


def test_forked_child_refuses_orphaned_parent_lock_and_leaves_parent_reference_live() -> None:
    if sys.platform != "linux":
        pytest.skip("native Linux inherited-reference refusal")
    import select
    import signal

    token = diagnostics.process_start_time(os.getpid())
    assert token is not None
    with process_exit.open_process(os.getpid(), token) as reference:
        reader, writer = os.pipe()
        reference._lock.acquire()
        try:
            child = os.fork()
        except BaseException:
            reference._lock.release()
            os.close(reader)
            os.close(writer)
            raise
        if child == 0:
            os.close(reader)
            try:
                for operation in ("wait", "close", "__enter__"):
                    try:
                        getattr(reference, operation)(*([0] if operation == "wait" else []))
                    except RuntimeError as exc:
                        if "another process" not in str(exc):
                            os._exit(2)
                    else:
                        os._exit(3)
                os.write(writer, b"refused")
            finally:
                os._exit(0)
        os.close(writer)
        finished = False
        try:
            ready, _, _ = select.select([reader], [], [], 3)
            assert ready and os.read(reader, 64) == b"refused"
            _, status = os.waitpid(child, 0)
            finished = True
            assert os.waitstatus_to_exitcode(status) == 0
        finally:
            reference._lock.release()
            os.close(reader)
            if not finished:
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)
        assert reference.wait(0) is False


def test_linux_identity_change_closes_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    from zdd import singleton_linux

    closed: list[int] = []
    monkeypatch.setattr(singleton_linux, "_open_pidfd", lambda _: 12345)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _: "different")
    monkeypatch.setattr(os, "close", closed.append)
    with pytest.raises(ProcessLookupError, match="identity"):
        process_exit._open_linux(123, "456")
    assert closed == [12345]


def test_linux_exit_between_open_and_identity_validation_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from zdd import singleton_linux

    closed: list[int] = []
    monkeypatch.setattr(singleton_linux, "_open_pidfd", lambda _: 12345)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _: "456")
    monkeypatch.setattr(diagnostic_exit, "wait_posix", lambda *_: True)
    monkeypatch.setattr(os, "close", closed.append)
    with pytest.raises(ProcessLookupError, match="exited"):
        process_exit._open_linux(123, "456")
    assert closed == [12345]


def test_linux_inactive_observation_can_capture_matching_exited_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd import singleton_linux

    closed: list[int] = []
    monkeypatch.setattr(singleton_linux, "_open_pidfd", lambda _: 12345)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _: "456")
    monkeypatch.setattr(diagnostic_exit, "wait_posix", lambda *_: True)
    monkeypatch.setattr(os, "close", closed.append)
    with process_exit._open_linux(123, "456", allow_exited=True) as reference:
        assert reference.wait(0) is True
    assert closed == [12345]


@pytest.mark.skipif(
    sys.platform not in {"linux", "win32"}, reason="native Linux/Windows process exit proof",
)
@pytest.mark.parametrize("wrong_token", [False, True])
@pytest.mark.parametrize("high_fd", [False, True])
def test_real_graceful_exit_uses_reference_opened_before_control(
    monkeypatch: pytest.MonkeyPatch, wrong_token: bool, high_fd: bool,
) -> None:
    if high_fd:
        if sys.platform != "linux":
            pytest.skip("Linux high pidfd identity/exit proof")
        import fcntl
        import resource
        from zdd import singleton_linux

        soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if 4096 >= soft_limit:
            pytest.skip("native descriptor limit does not admit an fd above 4096")
        original_open = singleton_linux._open_pidfd

        def open_high(pid: int) -> int:
            fd = original_open(pid)
            try:
                return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 4096)
            finally:
                os.close(fd)

        monkeypatch.setattr(singleton_linux, "_open_pidfd", open_high)
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; print('ready', flush=True); sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert child.stdin is not None and child.stdout is not None
    try:
        assert child.stdout.readline().strip() == "ready"
        token = diagnostics.process_start_time(child.pid)
        assert token is not None
        if wrong_token:
            with pytest.raises(ProcessLookupError, match="identity"):
                process_exit.open_process(child.pid, token + "1")
            assert child.poll() is None
        else:
            with process_exit.open_process(child.pid, token) as reference:
                assert reference.wait(0) is False
                monkeypatch.setattr(
                    diagnostics, "process_start_time",
                    lambda *_: pytest.fail("no late PID lookup after graceful control"),
                )
                child.stdin.close()
                assert reference.wait(5) is True
                child.wait(timeout=5)
    finally:
        if not child.stdin.closed:
            child.stdin.close()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
        child.stdout.close()
