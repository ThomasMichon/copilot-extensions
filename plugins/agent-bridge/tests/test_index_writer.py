"""The index writer: one thread that runs Host index and ledger jobs off the loop.

Jobs are data (a named compare-and-set operation with plain arguments), run in
submission order on one dedicated thread per event loop. A cancelled caller
withdraws a job that has not started and waits for one that has; a job's lock
bound starts at its submission, so time queued counts against it. Shutdown
cancels only jobs that have not started and refuses jobs submitted while it
joins the writer.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from single_instance_lease import AlreadyRunningError

from agent_bridge import hosted_cleanup_pending, hosted_transport_launch
from agent_bridge.hosted_cleanup_pending import HostedCleanupPendingError, HostedLedgerBusyError
from agent_bridge.session_host import host_index as host_index_module
from agent_bridge.session_host import index_writer
from agent_bridge.session_host.host_index import HostIndex, HostIndexFenceError, HostRecord
from agent_bridge.session_host.index_writer import (
    IndexJob,
    LedgerJob,
    held_wait,
    run_index_job,
    shutdown_index_writer,
    warn_if_on_loop,
)


class _Index:
    """Records each ``register`` and the thread that ran it; blocks while ``gate`` is clear."""

    def __init__(self) -> None:
        self.ran: list[tuple[Any, str]] = []
        self.threads: list[threading.Thread] = []
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.gate.set()

    def register(self, value: Any) -> Any:
        self.entered.set()
        assert self.gate.wait(10)
        self.ran.append((value, threading.current_thread().name))
        self.threads.append(threading.current_thread())
        return value


def _job(index: _Index, value: Any) -> IndexJob:
    return IndexJob(index, "register", (value,))


async def _until(event: threading.Event) -> None:
    for _ in range(500):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the writer never started the job")


@pytest.mark.parametrize(
    "code", [lambda: None, len, functools.partial(len, ()), _Index().register],
)
def test_a_job_takes_data_never_code(code: Any) -> None:
    with pytest.raises(TypeError):
        IndexJob(_Index(), "register", (code,))
    with pytest.raises(TypeError):
        IndexJob(_Index(), "register", kwargs={"record": code})


def test_unknown_operations_and_an_off_loop_apply_are_refused() -> None:
    with pytest.raises(ValueError):
        IndexJob(_Index(), "prune_dead")
    with pytest.raises(ValueError):
        LedgerJob("release", "s1")
    with pytest.raises(TypeError):
        IndexJob(_Index(), "fenced_launch", kwargs={"apply": print})
    IndexJob(_Index(), "fenced_launch", kwargs={"apply": None})


@pytest.mark.asyncio
async def test_jobs_run_in_submission_order_on_one_writer_thread() -> None:
    index = _Index()
    results = await asyncio.gather(*(run_index_job(_job(index, n), "job") for n in range(8)))

    assert results == list(range(8))
    assert [value for value, _ in index.ran] == list(range(8))
    threads = {name for _, name in index.ran}
    assert len(threads) == 1
    assert threads.pop().startswith("agent-bridge-index-writer")
    assert threading.current_thread().name not in {name for _, name in index.ran}


@pytest.mark.asyncio
async def test_a_cancelled_caller_waits_for_its_job_then_raises() -> None:
    index = _Index()
    index.gate.clear()
    task = asyncio.ensure_future(run_index_job(_job(index, "x"), "job"))
    await _until(index.entered)

    task.cancel()
    await asyncio.sleep(0.05)
    # Never abandoned mid-transaction: the caller is still waiting.
    assert not task.done()

    index.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    assert [value for value, _ in index.ran] == ["x"]


@pytest.mark.asyncio
async def test_a_caller_cancelled_while_its_job_is_queued_withdraws_it() -> None:
    """A job that has not started is withdrawn: its caller returns at once,
    and the job never runs, so nothing commits after the caller lets go."""
    index = _Index()
    index.gate.clear()
    running = asyncio.ensure_future(run_index_job(_job(index, "running"), "job"))
    await _until(index.entered)
    queued = asyncio.ensure_future(run_index_job(_job(index, "queued"), "job"))
    outcome = asyncio.ensure_future(index_writer.index_job_outcome(_job(index, "outcome")))
    await asyncio.sleep(0.02)

    queued.cancel()
    outcome.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(queued, timeout=1)
    work, interrupted = await asyncio.wait_for(outcome, timeout=1)
    assert work.cancelled() and interrupted
    # The running job still holds the writer: the withdrawn callers did not wait for it.
    assert not running.done()

    index.gate.set()
    assert await asyncio.wait_for(running, timeout=10) == "running"
    assert await run_index_job(_job(index, "after"), "job") == "after"
    assert [value for value, _ in index.ran] == ["running", "after"]


@pytest.mark.asyncio
async def test_shutdown_cancels_unstarted_jobs_and_a_later_job_gets_a_fresh_writer() -> None:
    loop = asyncio.get_running_loop()
    index = _Index()
    index.gate.clear()
    running = asyncio.ensure_future(run_index_job(_job(index, "running"), "job"))
    await _until(index.entered)
    queued = asyncio.ensure_future(run_index_job(_job(index, "queued"), "queued job"))
    await asyncio.sleep(0.02)

    stopping = loop.run_in_executor(None, shutdown_index_writer, loop)
    with pytest.raises(RuntimeError, match="queued job was not run"):
        await asyncio.wait_for(queued, timeout=10)
    # The running job is joined, never cancelled.
    assert not stopping.done()
    index.gate.set()
    await asyncio.wait_for(stopping, timeout=10)
    assert await running == "running"
    joined = index.threads[0]
    assert not joined.is_alive()

    # After the join, a later job starts a fresh writer; the old one is gone.
    assert await run_index_job(_job(index, "later"), "job") == "later"
    assert [value for value, _ in index.ran] == ["running", "later"]
    assert index.threads[1] is not joined
    await loop.run_in_executor(None, shutdown_index_writer, loop)


@pytest.mark.asyncio
async def test_a_job_submitted_while_shutdown_joins_is_refused() -> None:
    """The closing writer stays registered until its join returns: a job
    submitted meanwhile is refused, never run by a second writer that could
    outlive the shutdown."""
    loop = asyncio.get_running_loop()
    index = _Index()
    index.gate.clear()
    running = asyncio.ensure_future(run_index_job(_job(index, "running"), "job"))
    await _until(index.entered)
    closing = index_writer._writers[loop]
    queued = asyncio.ensure_future(run_index_job(_job(index, "queued"), "queued job"))
    await asyncio.sleep(0.02)
    stopping = loop.run_in_executor(None, shutdown_index_writer, loop)
    # The queued job's refusal shows the shutdown has begun.
    with pytest.raises(RuntimeError, match="queued job was not run"):
        await asyncio.wait_for(queued, timeout=10)

    with pytest.raises(RuntimeError, match="late job was not run: the index writer shut down"):
        await asyncio.wait_for(run_index_job(_job(index, "late"), "late job"), timeout=10)
    work, interrupted = await index_writer.index_job_outcome(_job(index, "late outcome"))
    assert work.cancelled() and not interrupted
    assert not stopping.done()
    # Still the one closing writer: no second writer was started.
    assert index_writer._writers[loop] is closing and closing.closing

    index.gate.set()
    await asyncio.wait_for(stopping, timeout=10)
    assert await running == "running"
    assert [value for value, _ in index.ran] == ["running"]
    assert loop not in index_writer._writers


@pytest.mark.asyncio
async def test_a_failed_join_leaves_the_writer_refusing_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    index = _Index()
    assert await run_index_job(_job(index, "first"), "job") == "first"
    executor = index_writer._writers[loop].executor

    def failed_join(*, wait: bool = True, cancel_futures: bool = False) -> None:
        raise OSError("join failed")

    monkeypatch.setattr(executor, "shutdown", failed_join)
    with pytest.raises(OSError, match="join failed"):
        shutdown_index_writer(loop)

    with pytest.raises(RuntimeError, match="was not run: the index writer shut down"):
        await run_index_job(_job(index, "after"), "after job")
    assert [value for value, _ in index.ran] == ["first"]

    monkeypatch.undo()
    await loop.run_in_executor(None, shutdown_index_writer, loop)
    assert loop not in index_writer._writers


@pytest.mark.asyncio
async def test_a_shut_down_executor_yields_a_failed_future() -> None:
    from concurrent.futures import ThreadPoolExecutor

    executor = ThreadPoolExecutor(max_workers=1)
    executor.shutdown(wait=True)

    work, interrupted = await held_wait(lambda: "never", executor)

    assert not interrupted
    assert isinstance(work.exception(), RuntimeError)


def test_a_lock_wait_off_any_loop_is_not_flagged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="agent-bridge"):
        warn_if_on_loop("Host index")
    assert not caplog.records


@pytest.mark.asyncio
async def test_a_lock_wait_on_the_loop_warns_once_per_call_site(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(index_writer, "_warned", set())
    monkeypatch.delenv(index_writer.STRICT_ENV, raising=False)

    with caplog.at_level(logging.WARNING, logger="agent-bridge"):
        for _ in range(3):
            warn_if_on_loop("Host index")
        warn_if_on_loop("Host index")

    flagged = [r for r in caplog.records if "lock wait on the event loop thread" in r.getMessage()]
    assert len(flagged) == 2
    assert all(__file__ in r.getMessage() for r in flagged)




def _bridge_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count this test module as bridge code for the strict on-loop check."""
    monkeypatch.setattr(index_writer, "_PACKAGE", os.path.dirname(os.path.abspath(__file__)))
    monkeypatch.setattr(index_writer, "_warned", set())


@pytest.mark.asyncio
async def test_strict_mode_refuses_a_new_bridge_lock_wait_on_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bridge_tests(monkeypatch)
    with pytest.raises(RuntimeError, match="test_index_writer:test_strict_mode_refuses"):
        hosted_cleanup_pending.require_settled("s1")


@pytest.mark.asyncio
async def test_strict_mode_only_warns_for_a_legacy_bridge_lock_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _bridge_tests(monkeypatch)
    monkeypatch.setattr(index_writer, "LEGACY_ON_LOOP", frozenset({
        "test_index_writer:test_strict_mode_only_warns_for_a_legacy_bridge_lock_wait",
    }))
    with caplog.at_level(logging.WARNING, logger="agent-bridge"):
        hosted_cleanup_pending.require_settled("s1")
    assert any("lock wait on the event loop thread" in r.getMessage() for r in caplog.records)


_PROBE: dict[str, Any] = {}
# Code outside the (patched) bridge package, as a test fake awaited by bridge code is.
exec(compile("async def probe(caller):\n    return caller()\n", "<probe>", "exec"), _PROBE)


async def _plain(op: Any) -> Any:
    return await op


async def _wrapper_caller(wrapper: Any) -> Any:
    return await wrapper(_PROBE["probe"](index_writer._bridge_caller))


@pytest.mark.asyncio
@pytest.mark.parametrize(("listing", "expected"), [
    (None, "test_index_writer:_plain"),
    ("_PASS_THROUGH", "test_index_writer:_wrapper_caller"),
    ("_STACK_ROOT", None),
])
async def test_an_await_wrapper_attributes_a_lock_wait_as_its_listing_says(
    monkeypatch: pytest.MonkeyPatch, listing: str | None, expected: str | None,
) -> None:
    _bridge_tests(monkeypatch)
    if listing is not None:
        monkeypatch.setattr(index_writer, listing, frozenset({"test_index_writer:_plain"}))
    assert await _wrapper_caller(_plain) == expected


def test_every_legacy_on_loop_caller_still_exists() -> None:
    import importlib

    for entry in index_writer.LEGACY_ON_LOOP | index_writer._PASS_THROUGH | index_writer._STACK_ROOT:
        module, qualname = entry.split(":")
        target: Any = importlib.import_module(f"agent_bridge.{module}")
        parts = qualname.split(".")
        for part in parts[:-1] if "<locals>" in parts else parts:
            if part == "<locals>":
                break
            target = getattr(target, part)
        assert callable(target), entry


def test_a_subprocess_inside_a_transaction_is_refused(tmp_path: Path) -> None:
    index = HostIndex(tmp_path / "hosts.json")
    record = HostRecord(session_id="s1", port=9000, host_pid=111, child_pid=222)

    def spawn() -> None:
        subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=10)

    with pytest.raises(RuntimeError, match="subprocess.Popen inside an index or ledger transaction"):
        index.fenced_launch("s1", None, replacement=record, apply=spawn)


def test_production_leaves_the_transaction_guard_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(index_writer.STRICT_ENV, raising=False)
    index = HostIndex(tmp_path / "hosts.json")
    with index._locked_index():
        subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=10)


@pytest.mark.asyncio
async def test_a_job_that_would_await_is_refused() -> None:
    class _AsyncIndex:
        async def register(self, value: Any) -> Any:
            return value

    with pytest.raises(TypeError, match="never awaits"):
        await run_index_job(IndexJob(_AsyncIndex(), "register", (1,)), "test job")


def test_two_loops_in_two_threads_never_lose_a_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each loop has its own writer; the process lock queues them, so no
    registration is lost and the lease never has to poll in-process."""
    polls = 0

    class _Clock:
        monotonic = staticmethod(time.monotonic)

        @staticmethod
        def sleep(seconds: float) -> None:
            nonlocal polls
            polls += 1
            time.sleep(seconds)

    monkeypatch.setattr(host_index_module, "time", _Clock)
    path = tmp_path / "hosts.json"
    per_loop = 25
    start = threading.Barrier(2)
    errors: list[BaseException] = []

    def writer(tag: str) -> None:
        async def main() -> None:
            index = HostIndex(path)
            start.wait(10)
            await asyncio.gather(*(
                run_index_job(IndexJob(index, "register", (HostRecord(
                    session_id=f"{tag}{i}", port=9000 + i, host_pid=111, child_pid=222,
                ),)), f"register {tag}{i}")
                for i in range(per_loop)
            ))

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(main())
        except BaseException as exc:
            errors.append(exc)
        finally:
            shutdown_index_writer(loop)
            loop.close()

    threads = [threading.Thread(target=writer, args=(tag,)) for tag in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert not errors
    assert {r.session_id for r in HostIndex(path).all()} == {
        f"{tag}{i}" for tag in "ab" for i in range(per_loop)
    }
    assert polls == 0


class _Members:
    """Which pinned pids the settle step sees as exited."""

    def __init__(self) -> None:
        self.alive: set[int] = set()

    def exited(self, pid: int, start: str | None) -> bool:
        return pid not in self.alive


@pytest.fixture
def members(monkeypatch: pytest.MonkeyPatch) -> _Members:
    m = _Members()
    monkeypatch.setattr(hosted_cleanup_pending, "exited", m.exited)
    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 0.1)
    monkeypatch.setattr(hosted_transport_launch, "ELEVATED_EXIT_GRACE_S", 0.1)
    return m


@pytest.mark.asyncio
async def test_the_async_settle_check_matches_the_blocking_one(members: _Members) -> None:
    hosted_cleanup_pending.hold("s1", "n1", [(4242, "t")])
    hosted_cleanup_pending.hold("other", "n2", [(4343, "t")])
    members.alive = {4242}

    with pytest.raises(HostedCleanupPendingError):
        await hosted_cleanup_pending.require_settled_async("s1")
    # The sweep removed the other session's exited entry; this one is held.
    assert hosted_cleanup_pending._path("s1", "n1").exists()
    assert not hosted_cleanup_pending._path("other", "n2").exists()

    members.alive = set()
    await hosted_cleanup_pending.require_settled_async("s1")
    assert not hosted_cleanup_pending._path("s1", "n1").exists()


@pytest.mark.asyncio
async def test_a_busy_ledger_never_stalls_the_loop(members: _Members) -> None:
    hosted_cleanup_pending.hold("s1", "n1", [(4242, "t")])
    ticks = 0

    async def release_after_ticks() -> None:
        nonlocal ticks
        try:
            while ticks < 5:
                await asyncio.sleep(0.02)
                ticks += 1
        finally:
            hosted_cleanup_pending._LOCK.release()

    # Held in this thread until another coroutine has run: a settle check
    # waiting for it on the loop would never let that coroutine run.
    assert hosted_cleanup_pending._LOCK.acquire(timeout=5)
    releaser = asyncio.ensure_future(release_after_ticks())
    await asyncio.wait_for(hosted_cleanup_pending.require_settled_async("s1"), timeout=10)

    assert releaser.done() and ticks == 5
    assert not hosted_cleanup_pending._path("s1", "n1").exists()


def _record(session_id: str) -> HostRecord:
    return HostRecord(session_id=session_id, port=9001, host_pid=111, child_pid=222)


def _store_gate(path: Path) -> threading.Lock:
    return index_writer.process_lock(path.parent / f"{path.name}.lock")


@pytest.mark.asyncio
async def test_a_job_whose_bound_passed_while_queued_is_refused_before_any_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hosted_cleanup_pending, "_LEASE_TIMEOUT_S", 0.2)
    root = tmp_path / "absent"
    index = HostIndex(root / "hosts.json")
    index._LOCK_TIMEOUT_S = 0.2
    blocker = _Index()
    blocker.gate.clear()
    running = asyncio.ensure_future(run_index_job(_job(blocker, "running"), "job"))
    await _until(blocker.entered)
    register = asyncio.ensure_future(run_index_job(
        IndexJob(index, "register", (_record("s1"),)), "register",
    ))
    fence = asyncio.ensure_future(run_index_job(IndexJob(
        index, "fenced_launch", ("s1", None), {"replacement": _record("s1")},
    ), "fence"))
    settle = asyncio.ensure_future(run_index_job(LedgerJob("settle", "s1"), "settle"))
    await asyncio.sleep(0.3)
    blocker.gate.set()

    with pytest.raises(AlreadyRunningError):
        await asyncio.wait_for(register, timeout=10)
    with pytest.raises(HostIndexFenceError) as refused:
        await asyncio.wait_for(fence, timeout=10)
    assert refused.value.reason == "lock"
    with pytest.raises(HostedLedgerBusyError):
        await asyncio.wait_for(settle, timeout=10)
    assert await running == "running"
    # A timely register or first-launch fence would have provisioned the
    # root, and a settle would have created the ledger directory.
    assert not root.exists()
    assert not hosted_cleanup_pending._directory().exists()


@pytest.mark.asyncio
async def test_jobs_queued_behind_a_contended_lock_each_fail_one_bound_after_submission(
    tmp_path: Path,
) -> None:
    """Not one bound after each other: four jobs queued together on a held
    lock all fail by about one bound, instead of the last after four."""
    path = tmp_path / "hosts.json"
    index = HostIndex(path)
    index._LOCK_TIMEOUT_S = 0.4
    gate = _store_gate(path)
    assert gate.acquire(timeout=5)
    try:
        started = time.monotonic()
        results = await asyncio.wait_for(asyncio.gather(*(
            run_index_job(IndexJob(index, "register", (_record(f"s{n}"),)), "register")
            for n in range(4)
        ), return_exceptions=True), timeout=10)
        elapsed = time.monotonic() - started
    finally:
        gate.release()

    assert all(isinstance(result, AlreadyRunningError) for result in results)
    assert 0.35 <= elapsed < 1.0
    assert HostIndex(path).all() == []


@pytest.mark.asyncio
async def test_a_job_that_starts_late_waits_only_for_the_rest_of_its_bound(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hosts.json"
    index = HostIndex(path)
    index._LOCK_TIMEOUT_S = 1.0
    blocker = _Index()
    blocker.gate.clear()
    running = asyncio.ensure_future(run_index_job(_job(blocker, "running"), "job"))
    await _until(blocker.entered)
    gate = _store_gate(path)
    assert gate.acquire(timeout=5)
    try:
        started = time.monotonic()
        register = asyncio.ensure_future(run_index_job(
            IndexJob(index, "register", (_record("s1"),)), "register",
        ))
        await asyncio.sleep(0.6)
        blocker.gate.set()
        with pytest.raises(AlreadyRunningError):
            await asyncio.wait_for(register, timeout=10)
        elapsed = time.monotonic() - started
    finally:
        gate.release()

    assert await running == "running"
    # Its lock wait began 0.6 s late and ended at its bound, not a full bound later.
    assert 0.95 <= elapsed < 1.4


@pytest.mark.asyncio
async def test_a_ledger_gate_held_past_the_bound_fails_busy_and_frees_the_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another thread keeping the ledger's process gate past the bound fails
    the step as busy, as a busy lease does, instead of holding the writer."""
    monkeypatch.setattr(hosted_cleanup_pending, "_LEASE_TIMEOUT_S", 0.2)
    held, release = threading.Event(), threading.Event()

    def hold_gate() -> None:
        with hosted_cleanup_pending._LOCK:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold_gate, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        started = time.monotonic()
        with pytest.raises(HostedLedgerBusyError):
            await asyncio.to_thread(hosted_cleanup_pending.hold, "s1", "n2", [(4343, "t")])
        with pytest.raises(HostedCleanupPendingError):
            await asyncio.wait_for(hosted_cleanup_pending.require_settled_async("s1"), timeout=5)
        elapsed = time.monotonic() - started
        # The writer is not stuck behind the held gate.
        index = _Index()
        nxt = await asyncio.wait_for(run_index_job(_job(index, "next"), "job"), timeout=1)
        assert nxt == "next"
    finally:
        release.set()
        holder.join(5)

    assert elapsed < 2.0
    assert not hosted_cleanup_pending._directory().exists()
