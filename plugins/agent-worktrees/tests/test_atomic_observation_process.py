"""The real local facade with injected native roots and owned pipe readers."""

import io
import platform
import runpy
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import push_timeout as pt

launch = runpy.run_path(str(
    Path(__file__).resolve().parents[3] / "libs" / "agent-procutil" / "tests"
    / "test_windows_observation_spawn.py"
))["launch"]
_LIMBO_LOCK: Any = getattr(threading, "_active_limbo_lock")
_LIMBO: Any = getattr(threading, "_limbo")


class Root:
    stdin: Any = None
    returncode: int | None = None

    def __init__(self) -> None:
        self.stdout = io.BytesIO(b"a\r\nb\rc\xff")
        self.stderr = io.BytesIO(b"err\r\n")
        self.closed = False

    def wait(self, timeout: float) -> int:
        self.returncode = 0
        return 0

    def close(self) -> None:
        assert self.returncode == 0 and self.stdout.closed and self.stderr.closed
        self.closed = True


def test_real_facade_decoding_and_confirmed_native_close(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    assert facade.communicate(timeout=10) == ("a\nb\nc�", "err\n")
    assert not root.closed
    facade.begin_cleanup()
    facade.wait(timeout=0)
    facade.communicate(timeout=0)
    facade.close()
    assert root.closed and all(not reader.thread.is_alive() for reader in facade.readers)


def test_zero_wait_settlement_never_renews_clock_or_starts_unattempted_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    facade = pt._ObservationProcess(["git"], command_deadline=5, cleanup_deadline=10)
    facade.attach(root, object())
    facade.begin_cleanup()
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: pytest.fail("renewed clock")))
    assert facade.communicate(timeout=0) == ("", "")
    facade.wait(timeout=0)
    facade.close()
    assert root.closed and all(not reader.attempted for reader in facade.readers)


def test_partial_reader_start_retains_every_record_and_zero_wait_can_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    first = facade.readers[0]
    start = first.thread.start

    def interrupted_start() -> None:
        start()
        raise KeyboardInterrupt

    monkeypatch.setattr(first.thread, "start", interrupted_start)
    with pytest.raises(KeyboardInterrupt):
        facade.communicate(timeout=10)
    assert facade.native is root and first.attempted and not root.closed
    first.thread.join(10)
    facade.begin_cleanup()
    facade.communicate(timeout=0)
    facade.wait(timeout=0)
    facade.close()
    assert root.closed and len(facade.readers) == 2


def test_facade_rejects_unconfirmed_close() -> None:
    facade = pt._ObservationProcess(["git"], command_deadline=5, cleanup_deadline=10)
    facade.attach(Root(), object())
    with pytest.raises(RuntimeError):
        facade.close()


def test_reader_join_interruption_keeps_objects_until_actual_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    first = facade.readers[0]
    join = first.thread.join
    monkeypatch.setattr(first.thread, "join", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        facade.communicate(timeout=10)
    assert facade.native is root and len(facade.readers) == 2 and not root.closed
    monkeypatch.setattr(first.thread, "join", join)
    for reader in facade.readers:
        assert reader.done.wait(10)
    facade.begin_cleanup()
    facade.communicate(timeout=0)
    facade.wait(timeout=0)
    facade.close()
    assert root.closed


def test_genuine_thread_creation_failure_settles_without_clock_or_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    root.returncode = 0
    facade = pt._ObservationProcess(["git"], command_deadline=5, cleanup_deadline=10)
    facade.attach(root, object())
    calls = []

    def unavailable(*args: Any, **kwargs: Any) -> None:
        calls.append("creation")
        raise RuntimeError("cannot create thread")

    monkeypatch.setattr(threading, "_start_new_thread", unavailable)
    with pytest.raises(RuntimeError, match="cannot create"):
        facade.communicate(timeout=10)
    original = RuntimeError("original operation")
    error = pt.ObservationCleanupError("retained")
    error.process, error.job = facade, None
    error._job_empty_confirmed = True
    error.operation_error = original
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: pytest.fail("renewed D")))
    assert [error.try_settle() for _ in range(3)] == [True, True, True]
    assert root.closed and calls == ["creation"]
    assert error.operation_error is original


def test_runtime_error_with_pending_launch_remains_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    root.returncode = 0
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    reader = facade.readers[0]
    start = reader.thread.start

    def pending_launch() -> None:
        with _LIMBO_LOCK:
            _LIMBO[reader.thread] = reader.thread
        raise RuntimeError("launch outcome uncertain")

    monkeypatch.setattr(reader.thread, "start", pending_launch)
    error = pt.ObservationCleanupError("retained")
    error.process, error.job, error._job_empty_confirmed = facade, None, True
    try:
        with pytest.raises(RuntimeError, match="uncertain"):
            facade.communicate(timeout=10)
        assert error.try_settle() is False
        assert not root.closed and not reader.done.is_set()
        start()
        assert reader.done.wait(10)
        assert error.try_settle() is True
        assert root.closed
    finally:
        if reader.thread.ident is not None:
            reader.thread.join(10)
        with _LIMBO_LOCK:
            _LIMBO.pop(reader.thread, None)


def test_runtime_error_after_actual_launch_does_not_claim_never_started(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    root.returncode = 0
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    reader = facade.readers[0]
    start = reader.thread.start

    def launched() -> None:
        start()
        raise RuntimeError("after launch")

    monkeypatch.setattr(reader.thread, "start", launched)
    try:
        with pytest.raises(RuntimeError, match="after launch"):
            facade.communicate(timeout=10)
        assert reader.done.wait(10)
        error = pt.ObservationCleanupError("retained")
        error.process, error.job, error._job_empty_confirmed = facade, None, True
        assert error.try_settle() is True
        assert not getattr(reader, "never_started", False)
        assert root.closed
    finally:
        reader.thread.join(10)


def test_creation_failure_proof_is_nonblocking_and_retried_after_registry_unlock(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    root.returncode = 0
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    reader = facade.readers[0]
    monkeypatch.setattr(reader.thread, "start", lambda: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):
        facade.communicate(timeout=10)
    held, release = threading.Event(), threading.Event()

    def hold_registry() -> None:
        with _LIMBO_LOCK:
            held.set()
            assert release.wait(15)

    worker = threading.Thread(target=hold_registry)
    worker.start()
    error = pt.ObservationCleanupError("retained")
    error.process, error.job, error._job_empty_confirmed = facade, None, True
    try:
        assert held.wait(15)
        monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: pytest.fail("renewed D")))
        assert error.try_settle() is False
        assert not root.closed
    finally:
        release.set()
        worker.join(15)
    assert not worker.is_alive()
    assert error.try_settle() is True and root.closed


def test_interruption_before_launch_remains_uncertain_until_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    root.returncode = 0
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    facade.attach(root, object())
    reader = facade.readers[0]
    start = reader.thread.start
    monkeypatch.setattr(reader.thread, "start", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    error = pt.ObservationCleanupError("retained")
    error.process, error.job, error._job_empty_confirmed = facade, None, True
    try:
        with pytest.raises(KeyboardInterrupt):
            facade.communicate(timeout=10)
        assert error.try_settle() is False and not root.closed
        start()
        assert reader.done.wait(10)
        assert error.try_settle() is True and root.closed
    finally:
        if reader.thread.ident is not None:
            reader.thread.join(10)


@pytest.mark.parametrize("interrupted", [False, True])
def test_actual_observation_consumer_reaches_atomic_adapter_and_real_facade(
    launch: Any, monkeypatch: pytest.MonkeyPatch, interrupted: bool,
) -> None:
    from agent_procutil import owned_process

    launch.kernel.interrupt = interrupted
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: launch.clock[0]))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(owned_process, "require_caller_owned_support", lambda: None)
    monkeypatch.setattr("agent_procutil.spawn_sync_in_kill_on_close_job", lambda *a, **k: pytest.fail(
        "generic post-create assignment factory was used",
    ))
    if interrupted:
        with pytest.raises(pt.ObservationCleanupError) as captured:
            pt._run_observation(["git"], cwd=r"C:\fixture", env={}, timeout=10, deadline=110)
        error = captured.value
        assert error.process.native._handle == 601
        assert error.process.stdout is launch.streams[0] and not launch.streams[0].closed
        assert isinstance(error.operation_error, KeyboardInterrupt)
        assert error.try_settle() is True
        assert "zero-job" in launch.calls
    else:
        result = pt._run_observation(["git"], cwd=r"C:\fixture", env={}, timeout=10, deadline=110)
        assert result.stdout == result.stderr == "" and result.returncode == 0
    assert ("close", 601) in launch.calls
    assert all(stream.closed for stream in launch.streams)


@pytest.mark.parametrize("cancellation", [KeyboardInterrupt(), SystemExit(2)])
def test_cleanup_phase_cancellation_survives_atomic_consumer_settlement(
    launch: Any, monkeypatch: pytest.MonkeyPatch, cancellation: BaseException,
) -> None:
    from agent_procutil import owned_process

    launch.kernel.cancel_cleanup = cancellation
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: launch.clock[0]))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(owned_process, "require_caller_owned_support", lambda: None)
    with pytest.raises(pt.ObservationCleanupError) as captured:
        pt._run_observation(["git"], cwd=r"C:\fixture", env={}, timeout=10, deadline=110)
    error = captured.value
    assert error.operation_error is cancellation and not error.job.closed
    assert error.process.native._handle == 601
    assert error.try_settle() is True
    assert error.operation_error is cancellation


@pytest.mark.parametrize("phase", ["attributes", "created"])
def test_actual_consumer_propagates_command_cutoff_through_native_setup(launch: Any, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    method = "UpdateProcThreadAttribute" if phase == "attributes" else "CreateProcessW"
    original = getattr(launch.kernel, method)

    def consume_budget(*args: Any) -> Any:
        result = original(*args)
        launch.clock[0] = 106
        return result

    monkeypatch.setattr(launch.kernel, method, consume_budget)
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: launch.clock[0]))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    with pytest.raises(subprocess.TimeoutExpired):
        pt._run_observation(["git"], cwd=r"C:\fixture", env={}, timeout=10, deadline=110)
    assert "resume" not in launch.calls
    assert launch.jobs[0].closed and all(stream.closed for stream in launch.streams)


@pytest.mark.parametrize("created", [False, True])
@pytest.mark.parametrize("expired", [False, True])
def test_actual_consumer_retains_uncertain_preparation_close(
    launch: Any, monkeypatch: pytest.MonkeyPatch, created: bool, expired: bool,
) -> None:
    from agent_procutil import _windows_caller_owned as native

    native_os: Any = getattr(native, "os")
    close, closed = native_os.close, []

    def interrupted_close(fd: int) -> None:
        closed.append(fd)
        close(fd)
        if len(closed) == 1:
            if expired:
                launch.clock[0] = 110
            raise KeyboardInterrupt("close outcome uncertain")

    launch.kernel.deny_attribute = not created
    monkeypatch.setattr(native_os, "close", interrupted_close)
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: launch.clock[0]))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    with pytest.raises(pt.ObservationCleanupError) as captured:
        pt._spawn_observation(
            ["git"], cwd=r"C:\fixture", env={}, deadline=110, command_deadline=105,
        )
    error = captured.value
    assert error.cleanup_resources == (("descriptor", closed[0]),)
    before = list(closed)
    assert [error.try_settle() for _ in range(3)] == [False, False, False]
    assert closed == before
    assert (error.process.native is not None) is created
    assert error._job_empty_confirmed
    assert launch.jobs[0].closed


def test_creation_refusal_with_uncertain_job_close_settles_through_owned_job(launch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    close = launch.kernel.CloseHandle
    launch.kernel.deny_attribute = True
    monkeypatch.setattr(launch.kernel, "CloseHandle", lambda handle: False if handle == 501 else close(handle))
    monkeypatch.setattr(pt, "time", SimpleNamespace(monotonic=lambda: launch.clock[0]))
    with pytest.raises(pt.ObservationCleanupError) as captured:
        pt._spawn_observation(
            ["git"], cwd=r"C:\fixture", env={}, deadline=110, command_deadline=105,
        )
    error = captured.value
    assert error.process.native is None and not error.cleanup_resources
    assert not error.job.closed and not error._job_empty_confirmed
    assert not any(isinstance(event, tuple) and event[0] == "create" for event in launch.calls)
    assert [error.try_settle() for _ in range(2)] == [True, True]
    assert launch.calls.count("zero-job") == 1 and error.job.closed


class _EmptyJob:
    closed = False

    def try_terminate_and_confirm_empty(self) -> bool:
        return True


def _refused_spawn(monkeypatch: pytest.MonkeyPatch, root: Any) -> None:
    from agent_procutil import _windows_caller_owned
    from agent_procutil.owned_process import OwnedCleanupError

    def refused(*args: Any, **kwargs: Any) -> None:
        raise OwnedCleanupError(root, _EmptyJob())

    monkeypatch.setattr(_windows_caller_owned, "spawn", refused)


def test_interrupted_attachment_keeps_returned_root_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root()
    root.returncode = 0
    _refused_spawn(monkeypatch, root)
    attach = pt._ObservationProcess.attach
    calls = []

    def interrupted_attach(self: Any, native: Any, job: Any) -> None:
        calls.append(native)
        if len(calls) == 1:
            raise KeyboardInterrupt("before the root was stored")
        attach(self, native, job)

    monkeypatch.setattr(pt._ObservationProcess, "attach", interrupted_attach)
    with pytest.raises(pt.ObservationCleanupError) as captured:
        pt._spawn_observation(["git"], cwd=None, env={}, deadline=1e20, command_deadline=1e20)
    error = captured.value
    assert error.process.native is None and not error.creation_refused
    assert isinstance(error.operation_error, KeyboardInterrupt)
    assert error.try_settle() is True
    assert calls == [root, root] and error.process.native is root and root.closed


def test_missing_root_without_refusal_evidence_never_settles() -> None:
    facade = pt._ObservationProcess(["git"], command_deadline=1e20, cleanup_deadline=1e20)
    error = pt.ObservationCleanupError("retained")
    error.process, error.job, error._job_empty_confirmed = facade, None, True
    assert [error.try_settle() for _ in range(2)] == [False, False]
