"""The Session Host launch model: no stale launch is mutated across an await.

``session_host_launch_fence`` makes "decide on a launch, await, then mutate a
replacement" structurally impossible instead of re-checking after each await:

1. One per-session launch lock is held for a whole launch-bound operation,
   awaits included, so this process never indexes a replacement meanwhile.
2. Another bridge replaces a launch only by adoption, and each operation
   commits once through the index's compare-and-set on launch identity and
   owner generation.
3. A missing index or an unexpected envelope is unknown (pending), never an
   absent launch; only explicit provisioning creates one.
4. Side effects are bound to the captured launch identity, never to the
   session id alone: a reap leaves the session-keyed bridge lock alone, and
   a process counts as exited only when the OS proves it gone.
5. A local reap commits a durable ``retiring`` intent before signalling.

One test group per rule: (a) a replacement attempt blocks on the launch lock
for each long operation; (b) a cross-process change -- a replacement, an
adopting owner, an undecodable row, or a lock/read/flush failure -- is
refused at every routed commit with ownership retained; (c) missing storage
is pending; (d) side effects are identity-bound -- the bridge lock is
retained, exit is OS-proven and the exit wait leaves the event loop free;
(e) flush failures before and after signalling, and the retirement they leave
is finished, never adopted.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge import session_cold_drain as cold_drain
from agent_bridge.session_host.codespace_transport import codespace_provider_call
from agent_bridge.session_host.host_index import (
    HostIndex,
    HostIndexFenceError,
    HostRecord,
    launch_identity,
)
from agent_bridge.session_host_launch_fence import LaunchFencePendingError, is_retiring
from agent_bridge.session_host_recovery_outcomes import apply_remote_recovery_outcome
from agent_bridge.session_launch_lock import (
    SessionLaunchLock,
    launch_lock_epoch,
    launch_lock_held,
    launch_lock_scope,
)
from agent_bridge.session_manager import RemoteHostRecoveryPendingError, SessionStatus
from agent_bridge.spawn_target import SpawnTarget

_DEAD_PID = 999990
_MALFORMED: dict[str, Any] = {
    "session_id": "s1", "port": 7000, "host_pid": 70, "child_pid": 71,
    "nonce": "newer-writer", "field_from_a_newer_writer": True,
}


def _record(nonce: str = "old-launch", *, boundary: str, host_pid: int = 10) -> HostRecord:
    # A non-local record already carries its forwarded port, so a refresh
    # that returns the same port publishes without rewriting the record.
    endpoint = {} if boundary == "local" else {"kind": boundary, "local_port": 5555}
    return HostRecord(
        session_id="s1", port=5555, host_pid=host_pid, child_pid=host_pid + 1, nonce=nonce,
        boundary=boundary, created_at=100.0, endpoint=endpoint,
        extra={"remote_authority_v2": True},
    )


def _local() -> SpawnTarget:
    return SpawnTarget(type="local", project="p", cwd="/w")


def _broken(*_args: object, **_kwargs: object) -> None:
    raise OSError("unavailable")


@contextmanager
def _lock_timeout(*_args: object, **_kwargs: object) -> Iterator[None]:
    raise OSError("lock timeout")
    yield  # pragma: no cover


class _Arm:
    """``arm()`` changes the launch underneath the site; ``check()`` proves it survived."""

    def __init__(
        self, manager: Any, failure: str, monkeypatch: pytest.MonkeyPatch, boundary: str,
    ) -> None:
        self.manager = manager
        self.failure = failure
        self.monkeypatch = monkeypatch
        self.boundary = boundary
        self.checks: list[Callable[[], None]] = []

    def __call__(self) -> None:
        assert not self.checks, "fired twice"
        manager, index = self.manager, self.manager._host_index
        path = index._path
        if self.failure == "superseded":
            # Another bridge adopted the session and indexed its own launch.
            replacement = _record("other-bridge", boundary=self.boundary, host_pid=_DEAD_PID - 20)
            HostIndex(path).register(replacement)
            self.checks.append(lambda: _assert_identity(manager, replacement))
            return
        raw = json.loads(path.read_text())
        if self.failure == "owner":
            # Same launch, adopted by another owner generation.
            row = {**raw["hosts"]["s1"], "owner_generation": "gen-other"}
            raw["hosts"]["s1"] = row
            path.write_text(json.dumps(raw))
            self.checks.append(lambda: _assert_raw_row(manager, row))
            return
        if self.failure == "malformed":
            raw["hosts"]["s1"] = dict(_MALFORMED)
            path.write_text(json.dumps(raw))
            self.checks.append(lambda: _assert_raw_row(manager, _MALFORMED))
            return
        current = HostIndex(path).get("s1")
        if self.failure == "lock":
            self.monkeypatch.setattr(index, "_locked_index", _lock_timeout)
        elif self.failure == "read":
            self.monkeypatch.setattr(index, "_load_or_raise", _broken)
        else:
            self.monkeypatch.setattr(index, "_flush", _broken)
        self.checks.append(lambda: _assert_identity(manager, current))

    def check(self) -> None:
        assert len(self.checks) == 1, "the await point was never reached"
        self.checks[0]()


def _assert_identity(manager: Any, survivor: HostRecord | None) -> None:
    current = HostIndex(manager._host_index._path).get("s1")
    if survivor is None:
        assert current is None
        return
    assert current is not None
    assert launch_identity(current) == launch_identity(survivor)
    assert current.port == survivor.port


def _assert_raw_row(manager: Any, row: dict[str, Any]) -> None:
    assert json.loads(manager._host_index._path.read_text())["hosts"]["s1"] == row


class _Proc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = 0

    def kill(self) -> None:
        self.killed += 1


class _Handle:
    """A forward or relay double whose await points can run a hook."""

    def __init__(self, *, port: int = 5555, hook: Callable[[], None] | None = None) -> None:
        self.port = port
        self.hook = hook
        self.started = 0
        self.stopped = 0
        self.cancelled = 0
        self.refreshed = 0
        self.nowait = 0
        self._proc = _Proc()
        self.is_alive = True

    def _run_hook(self) -> None:
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()

    async def establish(self) -> int:
        await asyncio.sleep(0)
        self._run_hook()
        return self.port

    async def refresh(self) -> int:
        self.refreshed += 1
        return await self.establish()

    async def start(self) -> None:
        self.started += 1
        await asyncio.sleep(0)
        self._run_hook()

    async def cancel(self) -> None:
        self.cancelled += 1

    async def stop(self) -> None:
        self.stopped += 1
        self._run_hook()

    def stop_nowait(self) -> None:
        self.nowait += 1

    @property
    def touched(self) -> bool:
        return bool(
            self.stopped or self.cancelled or self.refreshed or self.nowait or self._proc.killed
        )


def _session(manager: Any, target: SpawnTarget) -> Any:
    from agent_bridge.session_manager import Session

    session = Session("s1", "one", target, f"{target.type}:p")
    session.acp_session_id = "acp-1"
    manager._sessions["s1"] = session
    manager._db.create_session("s1", "one", None, "/w", target.type, "idle", time.time())
    return session


class _Calls:
    """Process-level and ownership side effects; none may run unadmitted."""

    def __init__(self, manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        import zdd.diagnostics

        self.calls: list[str] = []
        killed: set[int] = set()

        def record(name: str) -> Callable[..., None]:
            def call(*_args: object, **_kwargs: object) -> None:
                self.calls.append(name)
            return call

        def kill_pid(pid: int, **_kwargs: object) -> None:
            self.calls.append("kill_pid")
            killed.add(pid)

        live = zdd.diagnostics.lock_data_is_live
        # A recorded kill succeeds: its fake pid (which may name a real process
        # on another machine) is then gone.
        monkeypatch.setattr(
            zdd.diagnostics, "lock_data_is_live",
            lambda data: not (isinstance(data, dict) and data.get("pid") in killed)
            and live(data),
        )
        monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", kill_pid)
        monkeypatch.setattr(
            "agent_remote_driver.session_host.osutil.reap_zombie", record("reap_zombie"),
        )
        monkeypatch.setattr(manager, "_release_container_lock", record("container_lock"))
        monkeypatch.setattr(
            manager, "_release_unprotected_codespace_lock", record("codespace_lock"),
        )
        monkeypatch.setattr(manager, "_release_codespace_lock", record("codespace_claim_lock"))
        monkeypatch.setattr(manager, "_schedule_remote_reap", record("schedule_remote_reap"))
        monkeypatch.setattr(
            manager._db, "release_worktree_ownership", record("worktree_ownership"),
        )


def _old_client() -> Any:
    client = MagicMock()
    client.shutdown = AsyncMock()
    client.host_child_exit_code = 0
    return client


def _setup(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, boundary: str,
    *, host_pid: int = 10, target: SpawnTarget | None = None,
) -> tuple[Any, HostRecord, _Arm, _Calls]:
    session = _session(manager, target or SpawnTarget(type="codespace", project="p", cwd="/w"))
    old = _record(boundary=boundary, host_pid=host_pid)
    manager._host_index.register(old)
    return session, old, _Arm(manager, failure, monkeypatch, boundary), _Calls(manager, monkeypatch)


def _cold_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.cold_outages.latest", lambda *_args: {
        "interrupted_turns_json": "[]",
        "execution_json": json.dumps({"host": {"pid": 10}}),
    })


def _prompt(on_cancel: Callable[[], None]) -> asyncio.Future[None]:
    async def turn() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            on_cancel()
            raise

    return asyncio.ensure_future(turn())


# -- (a) a replacement attempt blocks on the session launch lock ----------------------


class _Blocker:
    """Attempts a same-process replacement while the operation is suspended.

    The attempt runs in a fresh context (it is not part of the operation),
    so it must wait for the launch lock; it may index its replacement only
    once the whole operation has returned.
    """

    def __init__(self, manager: Any, session: Any, *, in_operation: bool = True) -> None:
        self.manager = manager
        self.session = session
        self.in_operation = in_operation
        self.order: list[str] = []
        self.task: asyncio.Task[None] | None = None

    def __call__(self) -> None:
        assert self.task is None, "reached twice"
        assert self.session._lifecycle_lock.locked()
        if self.in_operation:
            assert launch_lock_held(self.session)
        path = self.manager._host_index._path

        async def replace_launch() -> None:
            async with self.session._lifecycle_lock:
                self.order.append("replacement")
                HostIndex(path).register(
                    _record("replacement", boundary="local", host_pid=_DEAD_PID - 40),
                )

        # A fresh context: the replacement is NOT part of the held operation.
        self.task = contextvars.Context().run(
            asyncio.get_running_loop().create_task, replace_launch(),
        )

    async def finish(self) -> None:
        self.order.append("operation")
        assert self.task is not None, "the await point was never reached"
        await asyncio.wait_for(self.task, timeout=5)
        assert self.order == ["operation", "replacement"]
        current = HostIndex(self.manager._host_index._path).get("s1")
        assert current is not None and current.nonce == "replacement"


async def _op_stop(manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "local", target=_local())
    blocker = _Blocker(manager, session)

    async def quiesce(*_args: object, **_kwargs: object) -> None:
        blocker()
        await asyncio.sleep(0)

    monkeypatch.setattr(manager, "_quiesce_session", quiesce)
    await manager.stop_session("s1")
    await blocker.finish()
    assert session.status == SessionStatus.STOPPED


async def _op_cold_drain(manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "local", target=_local())
    blocker = _Blocker(manager, session)
    client = _old_client()

    async def shutdown() -> None:
        blocker()
        await asyncio.sleep(0)

    client.shutdown = shutdown
    session.client = client
    _cold_outage(monkeypatch)
    async with cold_drain._lifecycle(session, time.monotonic() + 30):
        await cold_drain._settle(manager, session, old)
    await blocker.finish()
    assert session.client is None and session.status == SessionStatus.STOPPED


async def _op_settle_exited(manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "codespace")
    blocker = _Blocker(manager, session)
    client = _old_client()

    async def shutdown() -> None:
        blocker()
        await asyncio.sleep(0)

    client.shutdown = shutdown
    session.client = client
    await manager._settle_exited_host_client(session, old, client)
    await blocker.finish()
    assert session.client is None


async def _op_settle_dead_local(manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _old, _fire, _calls = _setup(
        manager, monkeypatch, "superseded", "local", host_pid=_DEAD_PID, target=_local(),
    )
    # The prompt task is not part of the operation, so it does not hold the lock.
    blocker = _Blocker(manager, session, in_operation=False)
    session._prompt_task = _prompt(blocker)
    await asyncio.sleep(0)
    assert await manager.settle_dead_local_session(session) is True
    await blocker.finish()


async def _op_recovery_outcome(manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "codespace")
    blocker = _Blocker(manager, session)
    manager._relays["s1"] = [_Handle(hook=blocker)]
    epoch = launch_lock_epoch(session)
    assert await apply_remote_recovery_outcome(
        manager, session, old, "dead", None, epoch=epoch,
    ) == 0
    await blocker.finish()
    assert "s1" not in manager._relays


async def _op_end_session(manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "codespace")
    blocker = _Blocker(manager, session)
    manager._relays["s1"] = [_Handle(hook=blocker)]
    monkeypatch.setattr(manager, "_remote_reap_far_side", AsyncMock(return_value=True))
    await manager._end_session_owned("s1")
    await blocker.finish()
    assert "s1" not in manager._sessions


OPERATIONS: dict[str, Callable[[Any, pytest.MonkeyPatch], Awaitable[None]]] = {
    "stop_session": _op_stop,
    "cold_drain_settle": _op_cold_drain,
    "settle_exited_host_client": _op_settle_exited,
    "settle_dead_local_session": _op_settle_dead_local,
    "apply_remote_recovery_outcome": _op_recovery_outcome,
    "end_session": _op_end_session,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(OPERATIONS))
async def test_a_replacement_waits_for_the_whole_launch_operation(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    await OPERATIONS[name](session_manager, monkeypatch)


@pytest.mark.asyncio
async def test_the_launch_lock_marks_only_its_holders_context() -> None:
    session = SimpleNamespace(_lifecycle_lock=SessionLaunchLock())

    async def held() -> bool:
        return launch_lock_held(session)

    assert not launch_lock_held(session)
    async with session._lifecycle_lock:
        assert launch_lock_held(session)
        async with launch_lock_scope(session):  # a nested step reuses the hold
            assert launch_lock_held(session)
        assert await asyncio.create_task(held())  # a child task inherits it
        fresh = contextvars.Context().run(asyncio.get_running_loop().create_task, held())
        assert not await fresh
        outliving = asyncio.Event()

        async def after_release() -> bool:
            await outliving.wait()
            return launch_lock_held(session)

        late = asyncio.create_task(after_release())
    outliving.set()
    assert not await late  # the mark lapses on release
    assert not launch_lock_held(session) and not session._lifecycle_lock.locked()


@pytest.mark.asyncio
async def test_the_stranded_host_sweep_leaves_a_busy_session_to_its_operation(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4819758962: the sweep reaps on the event loop, under the session's launch lock.

    The sweep's reap decision is made on the loop, never in a worker thread,
    so another operation that holds the session's launch lock is seen: the
    stranded Host is left to it and reaped by a later pass.
    """
    manager = session_manager
    session, old, _fire, calls = _setup(manager, monkeypatch, "superseded", "local", target=_local())
    stranded = replace(old, protocol_version=999)  # no compatible frontend; child stopped
    manager._host_index.register(stranded)
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: False)
    held, release = asyncio.Event(), asyncio.Event()

    async def operation() -> None:
        async with launch_lock_scope(session):
            held.set()
            await release.wait()

    task = contextvars.Context().run(asyncio.get_running_loop().create_task, operation())
    await held.wait()
    assert await manager.sweep_stranded_hosts() == 0
    assert calls.calls == []
    kept = HostIndex(manager._host_index._path).get("s1")
    assert kept is not None and launch_identity(kept) == launch_identity(stranded)
    release.set()
    await task
    assert await manager.sweep_stranded_hosts() == 1
    assert HostIndex(manager._host_index._path).get("s1") is None


def _roster(manager: Any, size: int, **fields: Any) -> list[HostRecord]:
    """``size`` local launches for sessions ``r0``, ``r1``, ... with ``fields``."""
    records = [
        replace(_record(f"launch-{i}", boundary="local"), session_id=f"r{i}", **fields)
        for i in range(size)
    ]
    for rec in records:
        manager._host_index.register(rec)
    return records


class _SweepWork:
    """Counts a sweep's units of work: probes, signals, fenced commits and index reads."""

    def __init__(self, manager: Any, monkeypatch: pytest.MonkeyPatch, *, child_alive: bool) -> None:
        self.counts = dict.fromkeys(("host_probe", "child_probe", "kill", "fence", "read"), 0)
        index = manager._host_index

        def counted(name: str, func: Callable[..., Any]) -> Callable[..., Any]:
            def call(*args: Any, **kwargs: Any) -> Any:
                self.counts[name] += 1
                return func(*args, **kwargs)
            return call

        monkeypatch.setattr(manager, "_rec_host_alive", counted("host_probe", lambda _rec: True))
        monkeypatch.setattr(
            manager, "_rec_child_alive", counted("child_probe", lambda _rec: child_alive),
        )
        monkeypatch.setattr(
            "agent_bridge.session_host_launch_fence._kill_pinned",
            counted("kill", lambda _pins, _group=None: True),
        )
        monkeypatch.setattr(index, "fenced_launch", counted("fence", index.fenced_launch))
        monkeypatch.setattr(index, "_load_or_raise", counted("read", index._load_or_raise))

    def take(self) -> dict[str, int]:
        counts, self.counts = self.counts, dict.fromkeys(self.counts, 0)
        return counts


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 10])
@pytest.mark.parametrize("roster", ["healthy", "busy", "retiring"])
async def test_the_stranded_host_sweep_work_is_linear_and_signals_only_reapable_hosts(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, roster: str, size: int,
) -> None:
    """4820355453: deterministic work counts for one sweep pass on the event loop.

    A healthy roster costs two in-memory liveness probes and one child probe
    per Host, with no index read, fenced commit or signal. A busy roster of
    stranded Hosts costs the same and is left whole to its operations, then
    reaped by the next pass. A retiring roster is finished once -- one pinned
    kill and two fenced commits (each one index read) per Host -- and the
    next pass does nothing.
    """
    manager = session_manager
    monkeypatch.setattr(manager, "_session_host_stale_reap_seconds", None)
    work = _SweepWork(manager, monkeypatch, child_alive=roster == "healthy")
    if roster == "retiring":
        _roster(manager, size, extra={"remote_authority_v2": True, "retiring": True})
    else:
        _roster(manager, size, protocol_version=1 if roster == "healthy" else 999)
    work.take()
    probes = {"host_probe": 2 * size, "child_probe": size, "kill": 0, "fence": 0, "read": 0}
    reaped = {"host_probe": 0, "child_probe": 0, "kill": size, "fence": 2 * size, "read": 2 * size}
    idle = dict.fromkeys(probes, 0)
    if roster == "healthy":
        assert await manager.sweep_stranded_hosts() == 0
        assert work.take() == probes
        assert await manager.sweep_stranded_hosts() == 0
        assert work.take() == probes
        assert len(manager._host_index.all()) == size
        return
    if roster == "retiring":
        assert await manager.sweep_stranded_hosts() == 0  # finished, not counted as stranded
        assert work.take() == reaped
        assert await manager.sweep_stranded_hosts() == 0
        assert work.take() == idle
        assert HostIndex(manager._host_index._path).all() == []
        return
    from agent_bridge.session_manager import Session

    sessions = [Session(f"r{i}", f"r{i}", _local(), "local:p") for i in range(size)]
    for session in sessions:
        manager._sessions[session.session_id] = session
    held, release = asyncio.Event(), asyncio.Event()

    async def operations() -> None:
        async with contextlib.AsyncExitStack() as stack:
            for session in sessions:
                await stack.enter_async_context(session._lifecycle_lock)
            held.set()
            await release.wait()

    task = contextvars.Context().run(asyncio.get_running_loop().create_task, operations())
    await held.wait()
    assert await manager.sweep_stranded_hosts() == 0
    assert work.take() == probes
    assert len(HostIndex(manager._host_index._path).all()) == size
    release.set()
    await task
    assert await manager.sweep_stranded_hosts() == size
    assert work.take() == {**reaped, "host_probe": 2 * size, "child_probe": size}
    assert HostIndex(manager._host_index._path).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["startup", "sweep"])
async def test_slow_background_reaps_yield_between_each_legacy_local_exit(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, operation: str,
    record_property: Callable[[str, object], None],
) -> None:
    manager = session_manager
    records = _roster(manager, 3, protocol_version=999)
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: False)
    gaps: list[float] = []
    signals: list[int] = []

    def wait_for_exit(_pins: Any, _group: Any = None) -> bool:
        signals.append(threading.get_ident())
        time.sleep(0.20)
        return True

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", wait_for_exit)

    async def unrelated() -> None:
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(unrelated())
    await asyncio.sleep(0)
    try:
        if operation == "startup":
            await manager.reattach_session_hosts(recover_cold=False)
        else:
            assert await manager.sweep_stranded_hosts() == len(records)
        await asyncio.sleep(0)
    finally:
        ticker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ticker
    record_property("slow_reap_roster", len(records))
    record_property("slow_reap_unrelated_max_gap_s", max(gaps))
    assert len(signals) == len(records)
    assert threading.get_ident() not in signals
    assert max(gaps) < 0.15
    assert not manager._host_index.all()


@pytest.mark.asyncio
@pytest.mark.parametrize(("orphan", "operation"), [
    (False, "resume"), (True, "resume"), (True, "stop"), (True, "end"),
])
async def test_cancelled_sweep_holds_lifecycle_until_legacy_worker_finishes(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, orphan: bool, operation: str,
) -> None:
    from agent_bridge.session_manager import Session

    manager = session_manager
    (rec,) = _roster(manager, 1, protocol_version=999)
    session = Session(rec.session_id, rec.session_id, _local(), "local:p")
    if not orphan:
        manager._sessions[rec.session_id] = session
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: False)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def wait_for_exit(_pins: Any, _group: Any = None) -> bool:
        loop.call_soon_threadsafe(entered.set)
        return release.wait(5)

    extant = asyncio.all_tasks()
    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", wait_for_exit)
    sweep: asyncio.Task[int] = asyncio.create_task(manager.sweep_stranded_hosts())
    relaunch: asyncio.Task[Any] | None = None

    async def admit() -> Any:
        if operation == "stop":
            return await manager.stop_session(rec.session_id, reap_host=True)
        if operation == "end":
            return await manager.end_session(rec.session_id)
        async with launch_lock_scope(session):
            return await manager._admit_relaunch(session)

    try:
        await asyncio.wait_for(entered.wait(), 2)
        for task in asyncio.all_tasks() - extant:
            task.cancel()
        if orphan:
            session.status = SessionStatus.STOPPED
            manager._db.create_session(
                rec.session_id, session.name, None, "/w", "local", "stopped", time.time(),
            )
            manager._sessions[rec.session_id] = session
        relaunch = asyncio.create_task(admit())
        done, _ = await asyncio.wait({sweep, relaunch}, timeout=0.05)
        assert not done
        assert rec.session_id in manager._hosted_reap_tasks
        assert manager._launch_lock_busy(rec.session_id)
        assert await manager.sweep_stranded_hosts() == 0
    finally:
        release.set()
        (outcome,) = await asyncio.gather(sweep, return_exceptions=True)
        if relaunch is not None:
            assert await asyncio.wait_for(relaunch, 2) is None
    assert isinstance(outcome, asyncio.CancelledError)
    assert not manager._host_index.all()
    assert not manager._hosted_reap_tasks and not manager._remote_reap_tasks


@pytest.mark.asyncio
async def test_background_lock_skips_a_waiter_between_release_and_handoff() -> None:
    lock = SessionLaunchLock()
    queued, acquired = asyncio.Event(), asyncio.Event()

    async def acquire_next() -> None:
        queued.set()
        async with lock:
            acquired.set()

    async with lock:
        waiter = asyncio.create_task(acquire_next())
        await queued.wait()
    assert not await lock.acquire_if_idle()
    await waiter
    assert acquired.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 10, 100])
async def test_a_steady_state_sweep_keeps_unrelated_loop_work_responsive(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, size: int,
    record_property: Callable[[str, object], None],
) -> None:
    """4820355453: a bounded flow measuring unrelated loop lag as the roster grows.

    The roster is the steady state a sweep revisits every pass: compatible
    Hosts and stranded Hosts whose child still runs, probed through the real
    pid checks. An unrelated coroutine ticks between passes; its largest gap
    is the longest the sweep held the loop. Nothing is signalled or read
    from storage, so the gap stays far below the generous bound at every size.
    Each pass's wall time is a sample; the roster size, sample count,
    nearest-rank p50/p95 and maxima are recorded as JUnit properties
    (``--junit-dir``). Fifty samples cannot qualify a tail.
    """
    manager = session_manager
    monkeypatch.setattr(manager, "_session_host_stale_reap_seconds", None)
    pid = os.getpid()  # alive for the whole test, so every Host is kept
    for i, rec in enumerate(_roster(manager, size, host_pid=pid, child_pid=pid)):
        if i % 2:
            manager._host_index.register(replace(rec, protocol_version=999))

    def never(*_args: object) -> None:
        raise AssertionError("a steady-state sweep never signals")

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", never)
    monkeypatch.setattr(manager._host_index, "fenced_launch", never)
    gaps: list[float] = []
    done = False

    async def unrelated() -> None:
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(0)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    ticker = asyncio.create_task(unrelated())
    await asyncio.sleep(0)
    samples: list[float] = []
    for _ in range(50):
        start = time.perf_counter()
        assert await manager.sweep_stranded_hosts() == 0
        samples.append(time.perf_counter() - start)
        await asyncio.sleep(0)
    done = True
    await ticker
    ranked = sorted(samples)

    def rank(percent: int) -> float:
        return ranked[-(-len(ranked) * percent // 100) - 1]

    for name, value in (
        ("sweep_roster", size), ("sweep_samples", len(ranked)), ("sweep_p50_s", rank(50)),
        ("sweep_p95_s", rank(95)), ("sweep_max_s", ranked[-1]), ("unrelated_max_gap_s", max(gaps)),
    ):
        record_property(name, value)
    assert len(manager._host_index.all()) == size
    assert len(gaps) >= 50
    assert max(gaps) < 0.25, f"unrelated loop work stalled {max(gaps):.3f}s at roster {size}"


@pytest.mark.asyncio
async def test_a_reap_admits_its_launch_after_this_bridge_claimed_the_record(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reap re-checks the launch, not the whole record.

    Startup reattach claims a record (rewriting only its ownership) before it
    decides to reap it, so the reap of that same launch still proceeds; a
    different launch indexed since the decision is left alone.
    """
    manager = session_manager
    _session_obj, old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "local",
                                              target=_local())
    decided = replace(old)  # the record as read before the claim
    manager._host_index.claim("s1", generation=manager._generation_id, owner_pid=1,
                              pid_alive=lambda _pid: False)
    claimed = manager._host_index.get("s1")
    assert claimed is not None and claimed.owner_generation == manager._generation_id
    assert claimed != decided
    assert await manager._reap_unless_busy(decided, "claimed, then reaped")
    assert HostIndex(manager._host_index._path).get("s1") is None

    replacement = replace(decided, nonce="new-launch")
    manager._host_index.register(replacement)
    assert not await manager._reap_unless_busy(decided, "a different launch")
    kept = HostIndex(manager._host_index._path).get("s1")
    assert kept is not None and launch_identity(kept) == launch_identity(replacement)


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["removed", "ended", None])
async def test_a_recovery_outcome_never_revives_a_session_ended_during_inspection(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, ended: str | None,
) -> None:
    """4819758936: an end that ran while recovery inspected the far side stands.

    Recovery inspects the remote Host before it takes the launch lock; the
    session can end meanwhile, retiring its record and target lock. The late
    "live" outcome re-verifies the session under the lock and recreates
    neither (``None``: a still-current session is recovered as before).
    """
    manager = session_manager
    target = SpawnTarget(type="codespace", project="p", cwd="/w", codespace={"name": "cs"})
    session = _session(manager, target)
    calls = _Calls(manager, monkeypatch)
    acquired: list[str] = []
    monkeypatch.setattr(manager, "_acquire_codespace_lock", lambda sid, _name: acquired.append(sid))
    if ended == "removed":
        manager._sessions.pop("s1")
    elif ended == "ended":
        session.status = SessionStatus.ENDED
    record = _record(boundary="codespace")
    recovered = await apply_remote_recovery_outcome(
        manager, session, None, "live", record, epoch=launch_lock_epoch(session),
    )
    current = HostIndex(manager._host_index._path).get("s1")
    if ended is None:
        assert recovered == 1 and acquired == ["s1"]
        assert current is not None and launch_identity(current) == launch_identity(record)
        return
    assert recovered == 0 and acquired == [] and current is None
    assert calls.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening", [True, False])
async def test_a_stale_absent_outcome_leaves_a_later_operations_ownership(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, intervening: bool,
) -> None:
    """4822279136: a delayed "missing" with no row cannot release a newer attempt.

    Recovery inspects a container Host with no index row. Meanwhile a resume
    takes the launch lock, acquires the target lock and launch-pending marker,
    and fails with cleanup pending, leaving no row. The late "missing" outcome
    has no record to compare, so it is fenced by the launch lock's epoch: it
    releases neither (without the intervening resume it settles as before).
    """
    manager = session_manager
    released: list[str] = []

    class _TargetLock:
        def __init__(self, key: str, **_kwargs: object) -> None:
            self.key = key

        def acquire(self) -> None:
            return None

        def release(self) -> None:
            released.append(self.key)

    monkeypatch.setattr("ssh_manager.TargetLock", _TargetLock)
    target = SpawnTarget(type="command", project="p", cwd="/w", container={"name": "box"})
    session = _session(manager, target)
    inspecting, answer = asyncio.Event(), asyncio.Event()

    async def recover_record(_sid: str) -> None:
        inspecting.set()
        await answer.wait()

    spawner = SimpleNamespace(
        boundary="container",
        can_inspect_without_wake=AsyncMock(return_value=True),
        recover_record=recover_record,
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.build_container_spawner",
        lambda *_a, **_kw: spawner,
    )
    if not intervening:
        manager._acquire_container_lock("s1", "box")
        manager._set_container_launch_pending("s1", True)
    recovery = asyncio.create_task(manager._recover_remote_host_records(session_ids={"s1"}))
    await inspecting.wait()
    if intervening:
        async with session._lifecycle_lock:  # the resume's attempt, cleanup pending
            manager._acquire_container_lock("s1", "box")
            manager._set_container_launch_pending("s1", True)
    answer.set()
    assert await recovery == 0
    assert manager._host_index.get("s1") is None
    container = target.container
    assert container is not None
    if intervening:
        assert manager._container_lock_sessions.get("s1") == "box" and released == []
        assert container.get("launch_pending_session_id") == "s1"
        manager._release_container_lock("s1")
    else:
        assert "s1" not in manager._container_lock_sessions and released == ["container:box"]
        assert "launch_pending_session_id" not in container


# -- (b) a cross-process change is refused at the commit, ownership retained ----------
#
# Each site sets itself up, arms ``fire`` where the launch can change (another
# bridge, an undecodable row, a failing index), runs, and checks that the stale
# caller changed nothing it does not own.

Site = Callable[[Any, pytest.MonkeyPatch, str], Awaitable[None]]


async def _forward_admission(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """4817699931: admission precedes selecting or refreshing a handle."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    existing = _Handle()
    manager._forwards["s1"] = existing
    fire()  # ``old`` was read before the launch lock was taken
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session):
            await manager._ensure_forward(old)
    fire.check()
    assert manager._forwards["s1"] is existing and not existing.touched
    assert calls.calls == []


async def _forward_commit(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """A forward whose port moved commits once; refused, it is cancelled unpublished."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    fwd = _Handle(port=6000, hook=fire)
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", lambda _endpoint: fwd,
    )
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session):
            await manager._ensure_forward(old)
    fire.check()
    assert fwd.cancelled == 1
    assert "s1" not in manager._forwards
    assert (old.port, old.endpoint.get("local_port")) == (5555, 5555)
    assert calls.calls == []


async def _remote_reap(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """An unconfirmed reap marks a changed launch nothing."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    old_relay = _Handle()
    manager._relays["s1"] = [old_relay]
    status = session.status

    async def remote_reap(*_args: object) -> bool:
        fire()
        return False

    monkeypatch.setattr(manager, "_remote_reap_far_side", remote_reap)
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session):
            await manager._reap_remote_launch(session, old)
    fire.check()
    assert old_relay.nowait == 1  # the held launch's own relay
    assert session.status == status != SessionStatus.FAILED
    assert calls.calls == []


def _reaped_then(fire: _Arm) -> Callable[..., Awaitable[bool]]:
    """A far-side reap that confirms exit after the launch changed underneath it."""

    async def far_side(*_args: object) -> bool:
        fire()
        return True

    return far_side


async def _check_end_session(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, *, during_reap: bool,
) -> None:
    """A changed launch is never adopted, and a confirmed exit releases nothing.

    4819015297: the targets and launch-pending marker are released only by
    the admitted retirement, so a reap confirmed before a refused retirement
    leaves them held (the real ``_remote_reap`` wrapper runs).
    """
    session, _old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    relay = _Handle(hook=None if during_reap else fire)
    manager._relays["s1"] = [relay]
    far_side = _reaped_then(fire) if during_reap else AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_remote_reap_far_side", far_side)
    with pytest.raises(LaunchFencePendingError):
        await manager._end_session_owned("s1")
    fire.check()
    assert relay.stopped == 1  # the held launch's own relay
    assert manager._sessions.get("s1") is session
    assert manager._db.get_session("s1") is not None
    assert session.status != SessionStatus.ENDED
    assert calls.calls == []


async def _end_session(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_end_session(manager, monkeypatch, failure, during_reap=False)


async def _end_session_reaped(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_end_session(manager, monkeypatch, failure, during_reap=True)


async def _stop_reap_remote(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """4819015297: a confirmed far-side exit, then a refused retirement, frees nothing."""
    session, _old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")

    async def quiesce(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(manager, "_quiesce_session", quiesce)
    monkeypatch.setattr(manager, "_remote_reap_far_side", _reaped_then(fire))
    status = session.status
    with pytest.raises(LaunchFencePendingError):
        await manager.stop_session("s1", reap_host=True)
    fire.check()
    assert session.status == status != SessionStatus.STOPPED
    assert calls.calls == []


async def _check_claim_release(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, *, released: bool,
) -> None:
    """4817700000: both release outcomes commit only while no launch is indexed.

    The retired launch's own targets were released by its admitted retirement
    before the provider call; nothing is released after the adoption.
    """
    target = SpawnTarget(
        type="codespace", project="p", cwd="/w", codespace={"name": "cs1"},
        caller_worktree="wt-1",
    )
    session, _old, fire, calls = _setup(manager, monkeypatch, failure, "codespace", target=target)
    monkeypatch.setattr(manager, "_remote_reap_far_side", AsyncMock(return_value=True))
    retired: list[str] = []

    def release(*_args: object) -> bool:
        retired.extend(calls.calls)
        fire()  # the retired launch's session is adopted during the provider call
        return released

    monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
    with pytest.raises(LaunchFencePendingError):
        await manager._end_session_owned("s1")
    fire.check()
    assert manager._sessions.get("s1") is session
    assert manager._db.get_session("s1") is not None
    assert session.status not in (SessionStatus.ENDED, SessionStatus.FAILED)
    assert retired == ["container_lock", "codespace_lock"]
    assert calls.calls == retired


async def _claim_released(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_claim_release(manager, monkeypatch, failure, released=True)


async def _claim_unconfirmed(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_claim_release(manager, monkeypatch, failure, released=False)


async def _check_stop(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, *, reap_host: bool,
) -> None:
    """4817699988: the stop and its worktree release commit with the held launch only."""
    session, _old, fire, calls = _setup(manager, monkeypatch, failure, "local", target=_local())

    async def quiesce(*_args: object, **_kwargs: object) -> None:
        fire()

    monkeypatch.setattr(manager, "_quiesce_session", quiesce)
    status = session.status
    with pytest.raises(LaunchFencePendingError):
        await manager.stop_session("s1", reap_host=reap_host)
    fire.check()
    assert session.status == status != SessionStatus.STOPPED
    assert calls.calls == []


async def _stop_detach(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_stop(manager, monkeypatch, failure, reap_host=False)


async def _stop_reap(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_stop(manager, monkeypatch, failure, reap_host=True)


async def _cold_drain_settle(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """4817699893: the drained client, status and turns settle only with the retirement."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "local", target=_local())
    client = _old_client()
    session.client = client
    status = session.status
    _cold_outage(monkeypatch)
    session._prompt_task = _prompt(fire)
    await asyncio.sleep(0)
    with pytest.raises(LaunchFencePendingError):
        async with cold_drain._lifecycle(session, time.monotonic() + 30):
            await cold_drain._settle(manager, session, old)
    fire.check()
    assert session.client is client and session.status == status
    client.shutdown.assert_not_awaited()
    client.mark_host_child_exited.assert_not_called()
    assert calls.calls == []


async def _recovery_dead(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """A late "dead" answer retires only the launch it inspected."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    fwd, relay = _Handle(), _Handle()
    manager._forwards["s1"] = fwd
    manager._relays["s1"] = [relay]
    epoch = launch_lock_epoch(session)
    fire()  # the launch changed after the read-only inspection's awaits
    if failure in ("superseded", "owner"):
        assert await apply_remote_recovery_outcome(
            manager, session, old, "dead", None, epoch=epoch,
        ) == 0
    else:
        with pytest.raises(LaunchFencePendingError):
            await apply_remote_recovery_outcome(manager, session, old, "dead", None, epoch=epoch)
    fire.check()
    assert manager._forwards["s1"] is fwd and manager._relays["s1"] == [relay]
    assert not fwd.touched and not relay.touched
    assert calls.calls == []


def _reattach_mocks(
    monkeypatch: pytest.MonkeyPatch, fire: _Arm, *, raise_after: bool,
) -> Any:
    sock = SimpleNamespace(
        attach=AsyncMock(return_value=SimpleNamespace(child_pid=11)), close=AsyncMock(),
    )
    monkeypatch.setattr(
        "agent_remote_driver.session_host.client.SessionHostClient.connect",
        AsyncMock(return_value=sock),
    )
    streams = SimpleNamespace(
        reader=object(), writer=object(), child_exit_code=9, aclose=AsyncMock(),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams", AsyncMock(return_value=streams),
    )
    new_client = MagicMock()
    new_client.shutdown = AsyncMock()

    async def start_streams(*_args: object, **_kwargs: object) -> None:
        fire()
        if raise_after:
            raise RuntimeError("child exited during start")

    new_client.start_streams = start_streams
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kwargs: new_client)
    return new_client


async def _check_reattach_refused(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str, *, raise_after: bool,
) -> None:
    """4819015371: a dead child of a changed launch raises the refusal.

    It is never an ordinary failed attach (``False``), which would let a
    resume start another child while the old record is kept; the client and
    status stay as they were.
    """
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "local", target=_local())
    client = _old_client()
    session.client = client
    status = session.status
    new_client = _reattach_mocks(monkeypatch, fire, raise_after=raise_after)
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session):
            await manager._reattach_one(old, session, new_status=SessionStatus.IDLE)
    fire.check()
    assert session.client is client
    client.mark_host_child_exited.assert_not_called()
    if raise_after:
        new_client.mark_host_child_exited.assert_not_called()
    assert session.status == status
    assert calls.calls == []


async def _reattach_dead_child(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    await _check_reattach_refused(manager, monkeypatch, failure, raise_after=False)


async def _reattach_dead_child_raised(
    manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    await _check_reattach_refused(manager, monkeypatch, failure, raise_after=True)


async def _reattach_prune(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """A failed reattach prunes only a launch still indexed after the attempt."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "local", target=_local())
    fwd, relay = _Handle(), _Handle()
    manager._forwards["s1"] = fwd
    manager._relays["s1"] = [relay]

    async def connect(*_args: object, **_kwargs: object) -> None:
        fire()
        raise OSError("refused")

    monkeypatch.setattr(
        "agent_remote_driver.session_host.client.SessionHostClient.connect", connect,
    )
    async with launch_lock_scope(session):
        result = await manager._reattach_one(
            old, session, new_status=SessionStatus.IDLE, prune_on_fail=True,
        )
    assert result is False
    fire.check()
    assert manager._forwards["s1"] is fwd and manager._relays["s1"] == [relay]
    assert not fwd.touched and not relay.touched
    assert calls.calls == []


async def _reap_retiring(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """4819015341: a retry of an already-retiring record is re-admitted first.

    An earlier attempt committed the ``retiring`` marker; the retry holds that
    record from a stale snapshot while the launch changes, and must refuse
    against the fresh index before any signal.
    """
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "local", target=_local())
    retiring = replace(old, extra={**old.extra, "retiring": True})
    manager._host_index.register(retiring)
    fire()
    with pytest.raises(LaunchFencePendingError) as raised:
        async with launch_lock_scope(session):
            await manager._reap_launch(retiring, "retry")
    assert not raised.value.signalled
    fire.check()
    assert calls.calls == []


async def _settle_dead_local(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """The launch changes while the dead turn is cancelled; nothing settles."""
    session, _old, fire, calls = _setup(
        manager, monkeypatch, failure, "local", host_pid=_DEAD_PID, target=_local(),
    )
    client = _old_client()
    session.client = client
    status = session.status
    session._prompt_task = _prompt(fire)
    await asyncio.sleep(0)
    assert await manager.settle_dead_local_session(session) is False
    fire.check()
    assert session.client is client
    client.mark_host_child_exited.assert_not_called()
    assert session.status == status
    assert calls.calls == []


async def _settle_exited_client(manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """The launch changes while the exited client shuts down; nothing settles."""
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "codespace")
    relay = _Handle()
    manager._relays["s1"] = [relay]
    client = _old_client()

    async def shutdown() -> None:
        fire()

    client.shutdown = shutdown
    session.client = client
    status = session.status
    await manager._settle_exited_host_client(session, old, client)
    fire.check()
    assert session.client is client and session.status == status
    assert manager._relays["s1"] == [relay] and not relay.touched
    assert calls.calls == []


# Admission-only fences never flush, so a flush failure cannot reach them; the
# claim-release commits run after the launch's row is retired, so no row is
# left for another owner generation to adopt.
_ADMISSION = ("superseded", "owner", "malformed", "lock", "read")
_COMMIT = (*_ADMISSION, "flush")
_NO_ROW = ("superseded", "malformed", "lock", "read")
SITES: dict[str, tuple[Site, tuple[str, ...]]] = {
    "forward_admission": (_forward_admission, _ADMISSION),
    "forward_port_commit": (_forward_commit, _COMMIT),
    "remote_reap_unconfirmed": (_remote_reap, _ADMISSION),
    "end_session_retire": (_end_session, _COMMIT),
    "end_session_reaped_retire": (_end_session_reaped, _COMMIT),
    "end_session_claim_released": (_claim_released, _NO_ROW),
    "end_session_claim_unconfirmed": (_claim_unconfirmed, _NO_ROW),
    "stop_detach": (_stop_detach, _ADMISSION),
    "stop_reap_local": (_stop_reap, _COMMIT),
    "stop_reap_remote": (_stop_reap_remote, _COMMIT),
    "cold_drain_settle": (_cold_drain_settle, _COMMIT),
    "recovery_dead": (_recovery_dead, _COMMIT),
    "reattach_dead_child": (_reattach_dead_child, _COMMIT),
    "reattach_dead_child_raised": (_reattach_dead_child_raised, _COMMIT),
    "reattach_prune": (_reattach_prune, _COMMIT),
    "reap_retiring_retry": (_reap_retiring, _COMMIT),
    "settle_dead_local": (_settle_dead_local, _COMMIT),
    "settle_exited_client": (_settle_exited_client, _COMMIT),
}
CASES = [
    pytest.param(site, failure, id=f"{site}-{failure}")
    for site, (_fn, failures) in SITES.items()
    for failure in failures
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("site", "failure"), CASES)
async def test_a_changed_launch_is_refused_at_the_commit(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, site: str, failure: str,
) -> None:
    run, _failures = SITES[site]
    await run(session_manager, monkeypatch, failure)


@pytest.mark.asyncio
async def test_an_unconfirmed_reap_of_the_held_launch_still_marks_it_failed(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, old, _fire, _calls = _setup(session_manager, monkeypatch, "superseded", "codespace")
    monkeypatch.setattr(session_manager, "_remote_reap_far_side", AsyncMock(return_value=False))
    with pytest.raises(RemoteHostRecoveryPendingError) as raised:
        async with launch_lock_scope(session):
            await session_manager._reap_remote_launch(session, old)
    assert not isinstance(raised.value, LaunchFencePendingError)
    assert session.status == SessionStatus.FAILED
    _assert_identity(session_manager, old)


# -- (c) missing or unexpected index storage is pending, not absent -----------------


@pytest.mark.parametrize(
    "content", [None, "{}", "[]", '{"version": 1}', '{"version": 2, "hosts": {}}'],
    ids=["missing", "empty", "list", "no-hosts", "version-2"],
)
def test_unknown_index_storage_never_admits_an_absent_launch(
    session_manager: Any, content: str | None,
) -> None:
    path = session_manager._host_index._path
    if content is None:
        path.unlink()
    else:
        path.write_text(content)
    applied: list[str] = []
    for expected in (None, _record(boundary="codespace")):
        with pytest.raises(LaunchFencePendingError) as raised:
            session_manager._fence_launch(
                "s1", expected, retire=expected is not None, allow_absent=True,
                apply=lambda: applied.append("applied"),
            )
        assert raised.value.reason == "read"
    assert applied == []
    assert (path.read_text() if content is not None else None) == content


def test_only_explicit_provisioning_creates_an_index(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    HostIndex.provision_root(fresh)
    assert json.loads((fresh / "index.json").read_text())["hosts"] == {}

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    HostIndex.provision_root(legacy)  # an existing root is not known to be empty
    index = HostIndex(legacy / "index.json")
    with pytest.raises(HostIndexFenceError) as raised:
        index.fenced_launch("s1", None)
    assert raised.value.reason == "read"
    first = _record(boundary="local")
    index.fenced_launch("s1", None, replacement=first)  # a first launch provisions it
    stored = HostIndex(legacy / "index.json").get("s1")
    assert stored is not None and launch_identity(stored) == launch_identity(first)


def _index_with(root: Path, row: object) -> HostIndex:
    HostIndex.provision_root(root)
    (root / "index.json").write_text(json.dumps({"version": 1, "hosts": {"s1": row}}))
    return HostIndex(root / "index.json")


@pytest.mark.parametrize(
    "change",
    [
        {"nonce": 17}, {"port": True}, {"port": 70000}, {"host_pid": -1}, {"child_pid": 71.0},
        {"owner_pid": False}, {"created_at": "yesterday"},
        {"created_at": 10**400}, {"host_pid": 2**31},
        {"resume_on_reattach": 1}, {"endpoint": None}, {"extra": []},
        {"extra": {"child_process_start": 17}}, {"extra": {"host_process_start": ["t"]}},
        {"extra": {"retiring": "yes"}}, {"extra": {"host_group_leader": 1}},
    ],
    ids=lambda change: "-".join(f"{key}={value!r}"[:48] for key, value in change.items()),
)
def test_a_mistyped_row_is_unknown_storage_not_a_launch(tmp_path: Path, change: dict[str, Any]) -> None:
    """4821811249 / 4822279075: dataclass construction checks no types, so admission does.

    A row whose field has the wrong type (a ``bool`` is not an ``int``), a
    negative or oversized pid, an impossible port, an age too large for a
    float (whose check raises rather than failing), or whose
    fenced ``extra`` entries are mistyped is kept verbatim as undecodable:
    loading the index does not raise, strict admission reports ``read``
    instead of handing a reattach a record it then fails on, and the row
    survives other sessions' writes. (A non-finite number makes the whole
    file unreadable instead: see ``test_host_index_strict_json``.)
    """
    row = {**asdict(_record(boundary="local")), **change}
    index = _index_with(tmp_path / "hosts", row)
    assert index.get("s1") is None
    with pytest.raises(HostIndexFenceError) as raised:
        index.admit("s1")
    assert raised.value.reason == "read"
    index.register(replace(_record(boundary="local"), session_id="s2"))
    assert json.loads((tmp_path / "hosts" / "index.json").read_text())["hosts"]["s1"] == row


@pytest.mark.parametrize(
    "row",
    [
        {"session_id": "s1", "port": 7000, "host_pid": 70, "child_pid": 71},
        {**asdict(_record(boundary="codespace")), "port": 0, "created_at": 100},
        {**asdict(_record(boundary="local")), "extra": {
            "host_process_start": None, "child_process_start": "42", "retiring": False,
        }},
    ],
    ids=["legacy-defaults", "zero-port", "unpinned-child"],
)
def test_legacy_and_placeholder_rows_still_admit(tmp_path: Path, row: dict[str, Any]) -> None:
    admitted = _index_with(tmp_path / "hosts", row).admit("s1")
    assert admitted is not None and asdict(admitted) == asdict(HostRecord(**row))


# -- (d) side effects are bound to the captured launch identity ---------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lock_during_kill",
    [None, {"session_id": "s1", "pid": 21, "start_time": "tok-21"}],
    ids=["own-lock", "replacement-lock"],
)
async def test_a_reap_retains_the_session_keyed_bridge_lock(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    lock_during_kill: dict[str, Any] | None,
) -> None:
    """4819758854: no unlink can be bound to the launch it means to clear.

    A replacement can publish its lock (an atomic ``os.replace``) between any
    final check and an unlink, so the reap never removes it; a stale lock is
    provable-liveness and harmless.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    lock = tmp_path / ".copilot" / "session-state" / "s1" / "bridge.lock"
    lock.parent.mkdir(parents=True)
    own = {"session_id": "s1", "pid": 11, "start_time": "tok-11"}
    lock.write_text(json.dumps(own))
    session = _session(session_manager, _local())
    old = replace(_record(boundary="local"), extra={"child_process_start": "tok-11"})
    session_manager._host_index.register(old)

    def kill_pinned(_pins: object, _group: object = None) -> bool:
        if lock_during_kill is not None:
            lock.write_text(json.dumps(lock_during_kill))
        return True

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", kill_pinned)
    async with launch_lock_scope(session):
        await session_manager._reap_launch(old, "test")
    assert HostIndex(session_manager._host_index._path).get("s1") is None
    assert json.loads(lock.read_text()) == (lock_during_kill or own)


@pytest.mark.asyncio
async def test_a_pinned_kill_never_signals_a_reused_pid(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, old, _fire, calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    pinned = replace(old, extra={"host_process_start": "tok-10", "child_process_start": "tok-11"})
    session_manager._host_index.register(pinned)
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda _pid: "another-process")
    async with launch_lock_scope(session):
        await session_manager._reap_launch(pinned, "test")
    assert "kill_pid" not in calls.calls
    assert HostIndex(session_manager._host_index._path).get("s1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kill_works", "observable", "retired"),
    [(True, True, True), (False, True, False), (False, False, False)],
    ids=["killed", "kill-failed", "unobservable"],
)
async def test_only_an_identity_proven_exit_retires_the_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
    kill_works: bool, observable: bool, retired: bool,
) -> None:
    """4819015321: what cannot be observed is alive or unknown, never exited.

    A refused kill (a failed ``taskkill``, ``EPERM``) leaves the pinned
    process alive with its token; a process whose identity cannot be read is
    not signalled. Neither is assumed gone where procfs is absent, so the
    retiring record stays as the cleanup obligation. The Host leads the
    group both run in (4845486989), which is signalled by the same pin.
    """
    session, old, _fire, calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    pinned = replace(old, extra={"host_process_start": "tok-10", "child_process_start": "tok-11"})
    session_manager._host_index.register(pinned)
    alive = {10: True, 11: True}

    def kill_pid(pid: int, **_kwargs: object) -> None:
        calls.calls.append("kill_pid")
        if kill_works:
            alive[pid] = False

    def killpg(pgid: int, sig: int) -> None:
        assert pgid == 10
        if sig == 0:
            if not any(alive.values()):
                raise ProcessLookupError
            return
        calls.calls.append("killpg")
        if kill_works:
            alive.update(dict.fromkeys(alive, False))

    monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", kill_pid)
    monkeypatch.setattr(os, "killpg", killpg, raising=False)
    monkeypatch.setattr(
        "agent_bridge.hosted_transport_launch._reap_original_host", lambda *_a: None,
    )
    monkeypatch.setattr("zdd.diagnostics._pid_alive", lambda pid: alive.get(pid, False))
    monkeypatch.setattr(
        "zdd.diagnostics.process_start_time",
        lambda pid: f"tok-{pid}" if observable and alive.get(pid) else None,
    )
    # No procfs, as on Windows and macOS, where an exit must not be assumed.
    monkeypatch.setattr("agent_bridge.session_host_launch_fence._is_zombie", lambda _pid: None)
    monkeypatch.setattr(
        "agent_bridge.session_host_launch_fence.sys", SimpleNamespace(platform="darwin"),
        raising=False,
    )
    async with launch_lock_scope(session):
        if retired:
            await session_manager._reap_launch(pinned, "test")
        else:
            with pytest.raises(LaunchFencePendingError) as raised:
                await session_manager._reap_launch(pinned, "test")
            assert (raised.value.reason, raised.value.signalled) == ("exit", True)
    stored = HostIndex(session_manager._host_index._path).get("s1")
    assert ({"kill_pid", "killpg"} & set(calls.calls) != set()) is observable
    if retired:
        assert stored is None
    else:
        assert stored is not None and is_retiring(stored)


@pytest.mark.parametrize("kill_works", [True, False], ids=["killed", "kill-failed"])
def test_an_unpinned_pid_must_be_proven_gone_too(
    monkeypatch: pytest.MonkeyPatch, kill_works: bool,
) -> None:
    """4819758875: a legacy record's tokenless pid is watched like a pinned one.

    Without a start-time token the pid is still killed and must then be
    proven gone by pid liveness; it never drops out of the exit check, so a
    refused kill cannot pass as an exit beside a pinned pid that did exit.
    """
    from agent_bridge import session_host_launch_fence as fence

    alive = {4242: True, 4243: True}

    def kill_pid(pid: int, **_kwargs: object) -> None:
        if kill_works or pid == 4243:
            alive[pid] = False

    monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", kill_pid)
    monkeypatch.setattr("agent_remote_driver.session_host.osutil.reap_zombie", lambda _pid: None)
    monkeypatch.setattr("zdd.diagnostics._pid_alive", lambda pid: alive.get(pid, False))
    monkeypatch.setattr(
        "zdd.diagnostics.process_start_time", lambda pid: "tok" if alive.get(pid) else None,
    )
    monkeypatch.setattr(fence, "_is_zombie", lambda _pid: None)
    assert fence._kill_pinned([(4242, None), (4243, "tok")]) is kill_works


@pytest.mark.asyncio
async def test_the_exit_wait_leaves_the_event_loop_free(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4819758983: the reap waits for exit in a worker thread, under the launch lock.

    The exit poll blocks for up to 0.5 s; run on the event loop it would
    stall every other session meanwhile. Here the "exit" is only observed
    once other work has run on the loop.
    """
    session, old, _fire, _calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    loop_ran = threading.Event()
    held: list[bool] = []

    def kill_pinned(_pins: object, _group: object = None) -> bool:
        held.append(session._lifecycle_lock.locked())
        return loop_ran.wait(timeout=2)

    async def other_work() -> None:
        await asyncio.sleep(0)
        loop_ran.set()

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", kill_pinned)
    async with launch_lock_scope(session):
        reap = asyncio.ensure_future(session_manager._reap_launch(old, "test"))
        await asyncio.gather(reap, other_work())
    assert held == [True]
    assert HostIndex(session_manager._host_index._path).get("s1") is None


@pytest.mark.asyncio
async def test_a_cancelled_reap_holds_the_launch_lock_until_its_worker_finishes(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled launch-bound reap never frees the lock while its worker can still act.

    The worker thread may still signal and commit after the operation is
    cancelled, so the session's launch lock stays held until it finishes;
    only then is the cancellation re-raised.
    """
    session, old, _fire, _calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    entered, proceed = threading.Event(), threading.Event()

    def kill_pinned(_pins: object, _group: object = None) -> bool:
        entered.set()
        return proceed.wait(timeout=5)

    async def operation() -> None:
        async with launch_lock_scope(session):
            await session_manager._reap_launch(old, "test")

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", kill_pinned)
    task = asyncio.create_task(operation())
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done() and session._lifecycle_lock.locked()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not session._lifecycle_lock.locked()
    assert HostIndex(session_manager._host_index._path).get("s1") is None


@pytest.mark.asyncio
async def test_a_shutdown_cancelling_every_task_still_waits_for_the_reap_worker(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4820429128: shutdown cancels the owner and every other Task at once.

    ``asyncio.run`` cancels all pending Tasks together. Were the worker a
    Task, its cancellation would read as finished while its thread could
    still signal and commit, and the owner would free the launch lock early.
    """
    session, old, _fire, _calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    entered, proceed = threading.Event(), threading.Event()

    def kill_pinned(_pins: object, _group: object = None) -> bool:
        entered.set()
        return proceed.wait(timeout=5)

    async def operation() -> None:
        async with launch_lock_scope(session):
            await session_manager._reap_launch(old, "test")

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", kill_pinned)
    before = asyncio.all_tasks()
    task = asyncio.create_task(operation())
    assert await asyncio.to_thread(entered.wait, 5)
    for pending in asyncio.all_tasks() - before:
        pending.cancel()
    await asyncio.sleep(0.05)
    try:
        assert not task.done() and session._lifecycle_lock.locked()
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not session._lifecycle_lock.locked()
    assert HostIndex(session_manager._host_index._path).get("s1") is None


@pytest.mark.asyncio
async def test_a_shutdown_cancelling_every_task_still_settles_a_provider_call() -> None:
    """4820429128's class, outside the fence: a launch-lock-held provider call.

    A CodeSpace provider call's receipt must persist before cancellation
    unwinds custody. Were its worker a Task, the shutdown that cancels every
    Task at once would read it as finished while the provider thread still
    ran, skipping the receipt and releasing the launch lock early.
    """
    entered, proceed = threading.Event(), threading.Event()
    receipts: list[str] = []

    def provider_call() -> str:
        entered.set()
        assert proceed.wait(timeout=5)
        return "created"

    async def operation() -> None:
        async with codespace_provider_call(provider_call) as result:
            receipts.append(result)

    before = asyncio.all_tasks()
    task = asyncio.create_task(operation())
    assert await asyncio.to_thread(entered.wait, 5)
    for pending in asyncio.all_tasks() - before:
        pending.cancel()
    await asyncio.sleep(0.05)
    try:
        assert not task.done()
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert receipts == ["created"]


# -- (e) durable intent before signalling -------------------------------------------


@pytest.mark.asyncio
async def test_a_flush_failure_before_signalling_has_no_effects(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, old, _fire, calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    monkeypatch.setattr(session_manager._host_index, "_flush", _broken)
    with pytest.raises(LaunchFencePendingError) as raised:
        async with launch_lock_scope(session):
            await session_manager._reap_launch(old, "test")
    assert (raised.value.reason, raised.value.signalled) == ("flush", False)
    assert calls.calls == []
    stored = HostIndex(session_manager._host_index._path).get("s1")
    assert stored is not None and not is_retiring(stored)


@pytest.mark.asyncio
async def test_a_failure_after_signalling_is_a_pending_cleanup_obligation(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, old, _fire, calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    index = session_manager._host_index
    flush = index._flush
    flushes: list[int] = []

    def second_flush_fails(*args: Any, **kwargs: Any) -> None:
        flushes.append(1)
        if len(flushes) == 2:
            raise OSError("disk unavailable")
        flush(*args, **kwargs)

    monkeypatch.setattr(index, "_flush", second_flush_fails)
    with pytest.raises(LaunchFencePendingError) as raised:
        async with launch_lock_scope(session):
            await session_manager._reap_launch(old, "test")
    assert (raised.value.reason, raised.value.signalled) == ("flush", True)
    assert "kill_pid" in calls.calls
    stored = HostIndex(index._path).get("s1")
    assert stored is not None and is_retiring(stored)
    assert session_manager._live_host_records() == []

    monkeypatch.setattr(index, "_flush", flush)
    # The stranded-host pass finishes the committed retirement.
    assert await session_manager._finish_interrupted_retirements() == 1
    assert HostIndex(index._path).get("s1") is None


@pytest.mark.asyncio
async def test_unconfirmed_exit_keeps_the_retiring_record(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, old, _fire, _calls = _setup(
        session_manager, monkeypatch, "superseded", "local", target=_local(),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host_launch_fence._kill_pinned", lambda _pins, _group=None: False,
    )
    with pytest.raises(LaunchFencePendingError) as raised:
        async with launch_lock_scope(session):
            await session_manager._reap_launch(old, "test")
    assert (raised.value.reason, raised.value.signalled) == ("exit", True)
    stored = HostIndex(session_manager._host_index._path).get("s1")
    assert stored is not None and is_retiring(stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("exits", [True, False], ids=["exited", "survives"])
async def test_resume_finishes_a_retirement_instead_of_reattaching(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, exits: bool,
) -> None:
    """4819758914: a resume never adopts a launch whose reap was decided.

    A ``retiring`` record is a committed reap decision. Resume finishes it
    first; while its exit is unproven the resume is pending, never a
    reattach to the old Host or a respawn beside it.
    """
    manager = session_manager
    session, old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "local", target=_local())
    manager._host_index.register(replace(old, extra={**old.extra, "retiring": True}))
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    reattach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_reattach_one", reattach)
    if not exits:
        monkeypatch.setattr(
            "agent_bridge.session_host_launch_fence._kill_pinned", lambda *_a: False,
        )
    async with launch_lock_scope(session):
        if exits:
            assert await manager._try_reattach_live_host(session) is False
        else:
            with pytest.raises(LaunchFencePendingError):
                await manager._try_reattach_live_host(session)
    reattach.assert_not_awaited()
    stored = HostIndex(manager._host_index._path).get("s1")
    if exits:
        assert stored is None
    else:
        assert stored is not None and is_retiring(stored)


# -- (f) target ownership settles only with an admitted retirement ------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "released"),
    [
        ("confirmed", True), ("replaced", False), ("busy", True),
        ("finished-elsewhere", False), ("unconfirmed", False),
    ],
)
async def test_a_background_reap_settles_only_the_retired_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, outcome: str, released: bool,
) -> None:
    """4819015270: a confirmed far-side exit releases the retired launch's targets.

    The record stays indexed, marked ``retiring``, until the far side confirms
    exit, so no replacement launch can take the targets meanwhile; the release
    then runs under the session lock and one launch fence. A launch indexed
    meanwhile keeps the targets, as does an unconfirmed exit, and a retirement
    another operation already finished (and settled) is not settled twice. An
    operation holding the session lock only delays the release.
    """
    manager = session_manager
    session = _session(manager, SpawnTarget(type="codespace", project="p", cwd="/w", container={}))
    old = _record(boundary="codespace")
    manager._host_index.register(old)
    releases: list[str] = []
    for name in ("_release_container_lock", "_release_unprotected_codespace_lock"):
        monkeypatch.setattr(manager, name, lambda *_args, _name=name: releases.append(_name))

    async def far_side(*_args: object) -> bool:
        if outcome == "replaced":
            manager._host_index.register(_record("replacement", boundary="codespace"))
        elif outcome == "finished-elsewhere":
            # Another operation (a resume) confirmed the stop and retired it.
            current = manager._host_index.get("s1")
            manager._fence_launch("s1", current, retire=True, confirmed_stop=True)
            manager._retirement_book().forget(current)
        return outcome != "unconfirmed"

    monkeypatch.setattr(manager, "_remote_reap_far_side", far_side)
    if outcome == "busy":
        held, done = asyncio.Event(), asyncio.Event()

        async def other_operation() -> None:
            async with launch_lock_scope(session):
                held.set()
                await done.wait()

        other = asyncio.create_task(other_operation())
        await held.wait()
        await manager._reap_launch(old, "test")
        await asyncio.sleep(0)
        assert releases == []
        done.set()
        await other
    else:
        async with launch_lock_scope(session):
            await manager._reap_launch(old, "test")
    tasks = list(manager._remote_reap_tasks)
    assert tasks
    await asyncio.gather(*tasks)
    assert bool(releases) is released
    stored = HostIndex(manager._host_index._path).get("s1")
    if outcome == "unconfirmed":
        assert stored is not None and is_retiring(stored)
    elif outcome == "replaced":
        assert stored is not None and stored.nonce == "replacement"
    else:
        assert stored is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["superseded", "flush"])
async def test_a_refused_reap_fails_the_resume_instead_of_respawning(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str,
) -> None:
    """4819015371: a resume never starts another child beside a kept launch.

    The live Host's child dies during the reattach and the launch changes
    before its reap commits. The refusal fails the resume instead of reading
    as a failed attach, which would fall through to spawning a fresh child.
    """
    manager = session_manager
    target = SpawnTarget(type="local", project="p", cwd=str(tmp_path))
    session, old, fire, calls = _setup(manager, monkeypatch, failure, "local", target=target)
    manager._host_index.register(replace(old, created_at=time.time()))
    session.status = SessionStatus.STOPPED
    session.event_log = MagicMock()
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    _reattach_mocks(monkeypatch, fire, raise_after=False)
    monkeypatch.setattr(
        "agent_bridge.session_manager.spawn",
        AsyncMock(side_effect=AssertionError("a refused reap must not respawn")),
    )
    with pytest.raises(LaunchFencePendingError):
        await manager.resume_session("s1")
    fire.check()
    assert calls.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "path"),
    [
        ("undecodable", "reattach"), ("undecodable", "no-acp"), ("undecodable", "cold"),
        ("mismatched", "reattach"), ("mistyped", "reattach"), ("mistyped", "cold"),
        ("overflowing", "reattach"), ("retiring", "no-acp"), ("retiring", "cold"),
        ("duplicated", "reattach"), ("duplicated", "cold"),
        ("local-ssh-kind", "reattach"), ("ssh-no-kind", "reattach"), ("ssh-no-kind", "cold"),
    ],
)
async def test_resume_admits_the_stored_launch_before_any_respawn(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    stored: str, path: str,
) -> None:
    """4820355400 / 4820355425 / 4821219798 / 4821811249 / 4822279075 / 4822792349 / 4826143903: every resume reads the index strictly first.

    An undecodable row (written by a newer bridge), one filed under this
    session's key that names another session, or one with a field of the
    wrong type or out of range (which would only fail later, at the
    reattach, or raise while the index loads), like an envelope whose
    repeated ``hosts`` key would hide the launch from a plain JSON read, or
    whose boundary and endpoint kind disagree about being a mesh SSH Host, is
    unknown storage, not an absent launch or that other session's Host, and a
    ``retiring`` row is a
    committed reap whose Host may still run. Whether the resume would reattach, recreate a session that
    never recorded an ACP id, or skip reattach for a cold relaunch, it
    reports pending instead of spawning a second child beside the launch.
    """
    manager = session_manager
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session, old, _fire, _calls = _setup(manager, monkeypatch, "superseded", "local", target=target)
    session.status = SessionStatus.STOPPED
    session.event_log = MagicMock()
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    respawn = AsyncMock(side_effect=AssertionError("resume must not respawn beside a stored launch"))
    monkeypatch.setattr("agent_bridge.session_manager.spawn", respawn)
    monkeypatch.setattr(manager, "_connect_via_session_host", respawn)
    row = {
        "undecodable": dict(_MALFORMED),
        "mismatched": {**asdict(old), "session_id": "s2"},
        "mistyped": {**asdict(old), "nonce": 17},
        "overflowing": {**asdict(old), "created_at": 10**400},
        "local-ssh-kind": {**asdict(old), "endpoint": {"kind": "ssh"}},
        "ssh-no-kind": {**asdict(old), "boundary": "ssh"},
    }.get(stored, {})
    live = json.dumps({"s1": asdict(old)})
    duplicated = f'{{"version": 1, "hosts": {live}, "hosts": {{}}}}'
    if stored == "duplicated":
        manager._host_index._path.write_text(duplicated)
        manager._host_index.refresh()
    elif stored != "retiring":
        raw = json.loads(manager._host_index._path.read_text())
        raw["hosts"]["s1"] = row
        manager._host_index._path.write_text(json.dumps(raw))
        manager._host_index.refresh()
    else:
        manager._host_index.register(replace(old, extra={**old.extra, "retiring": True}))
        monkeypatch.setattr(
            "agent_bridge.session_host_launch_fence._kill_pinned", lambda *_a: False,
        )
    if path == "no-acp":
        session.acp_session_id = None
    elif path == "cold":
        monkeypatch.setattr(
            "agent_bridge.cold_outages.resume_policy",
            lambda *_args: {"state": "interrupted", "recovery_phase": "launching"},
        )
        monkeypatch.setattr("agent_bridge.cold_outages.settle_partial_replacement", AsyncMock())
        monkeypatch.setattr("agent_bridge.cold_outages.launching", lambda *_args: None)
    with pytest.raises(LaunchFencePendingError) as raised:
        await manager.resume_session("s1", allow_recreate=path == "no-acp")
    respawn.assert_not_awaited()
    if stored == "duplicated":
        assert raised.value.reason == "read"
        assert manager._host_index._path.read_text() == duplicated
    elif stored != "retiring":
        assert raised.value.reason == "read"
        _assert_raw_row(manager, row)
    else:
        assert (raised.value.reason, raised.value.signalled) == ("exit", True)
        kept = HostIndex(manager._host_index._path).get("s1")
        assert kept is not None and is_retiring(kept)


# -- an absent host root is "no launch"; a root without an index is unknown ----------


class _Respawned(Exception):
    """The resume was admitted past its launch check and reached a respawn."""


def _resume_rig(manager: Any, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """A stopped local session whose index lives at ``root``; a respawn raises."""
    _session(manager, SpawnTarget(type="local", cwd=str(root.parent)))
    session = manager._sessions["s1"]
    session.status = SessionStatus.STOPPED
    session.event_log = MagicMock()
    manager._host_index = HostIndex(root / "index.json", load=False)
    respawn = AsyncMock(side_effect=_Respawned())
    monkeypatch.setattr("agent_bridge.session_manager.spawn", respawn)
    monkeypatch.setattr(manager, "_connect_via_session_host", respawn)


@pytest.mark.asyncio
async def test_a_local_recovery_hold_clears_with_its_successful_retirement(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """4820429169: startup refusal, then a successful retry, then a resume.

    A pending local reattach at startup holds the session's recovery as
    inconclusive. Once a later fenced retirement proves that launch gone,
    remote recovery has nothing to inspect that could clear the hold, so the
    retirement itself must clear it or every resume pends forever.
    """
    manager = session_manager
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session, old, _fire, _calls = _setup(
        manager, monkeypatch, "superseded", "local", target=target,
    )
    old = replace(old, created_at=time.time())
    manager._host_index.register(old)
    session.status = SessionStatus.STOPPED
    session.event_log = MagicMock()
    manager._db.update_session_acp_id("s1", "acp-1")
    refused = AsyncMock(side_effect=LaunchFencePendingError("s1", "exit", signalled=True))
    with pytest.MonkeyPatch.context() as startup:
        startup.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
        startup.setattr(manager, "_rec_host_alive", lambda _rec: True)
        startup.setattr(manager, "_rec_child_alive", lambda _rec: True)
        startup.setattr(manager, "_claim_host_record", lambda _rec: True)
        startup.setattr(manager, "_reattach_one", refused)
        assert await manager.reattach_session_hosts(
            remote_recovery_timeout=5.0, recover_cold=False,
        ) == 0
    refused.assert_awaited_once()
    assert "s1" in manager._remote_recovery_inconclusive
    session = manager._sessions["s1"]
    session.target = target  # the startup merge refreshed the stored placeholder cwd
    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", lambda *_a: True)
    async with launch_lock_scope(session):
        await manager._reap_launch(manager._host_index.get("s1"), "retry")
    assert HostIndex(manager._host_index._path).get("s1") is None
    respawn = AsyncMock(side_effect=_Respawned())
    monkeypatch.setattr("agent_bridge.session_manager.spawn", respawn)
    monkeypatch.setattr(manager, "_connect_via_session_host", respawn)
    with pytest.raises(_Respawned):
        await manager.resume_session("s1")


@pytest.mark.asyncio
async def test_no_recovery_hold_is_set_for_an_already_retired_local_launch(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late hold on a retired local launch would outlive the launch it names."""
    manager = session_manager
    _session_obj, old, _fire, _calls = _setup(
        manager, monkeypatch, "superseded", "local", target=_local(),
    )
    manager._fence_launch("s1", old, retire=True)
    assert manager._hold_inspected(old, discard_skipped=False, allow_absent=True) is False
    assert "s1" not in manager._remote_recovery_inconclusive


def test_a_strict_read_of_an_absent_root_creates_no_storage(tmp_path: Path) -> None:
    """A strict read never creates the root a later fence would trust.

    Every writer creates the host root and its index together, so an absent
    root proves no launch and every strict reader sees none. A fence that
    expected a launch is still ``read`` (a missing file never lets it settle
    ownership), and none of them leaves a root without an index behind.
    """
    root = tmp_path / "hosts"
    index = HostIndex(root / "index.json", load=False)
    rec = _record(boundary="local")
    assert index.admit("s1") is None
    assert index.retire_matching("s1", lambda _rec: True) is None
    assert index.release("s1", "gen", expected=rec) is False
    with pytest.raises(KeyError):
        index.claim(
            "s1", generation="gen", owner_pid=os.getpid(), pid_alive=lambda _pid: True, expected=rec,
        )
    with pytest.raises(HostIndexFenceError) as raised:
        index.fenced_launch("s1", rec, retire=True, allow_absent=True)
    assert raised.value.reason == "read"
    assert not root.exists()


def test_a_fence_expecting_no_launch_seeds_an_absent_root_as_its_creator(tmp_path: Path) -> None:
    """Ending a session that never launched commits on an absent root.

    The fence provisions the root and its empty index together, then
    compares under the lock as usual; a first launch's provisioning fence
    does the same and indexes the launch.
    """
    ended = HostIndex(tmp_path / "ended" / "index.json", load=False)
    applied: list[str] = []
    ended.fenced_launch("s1", None, apply=lambda: applied.append("ended"))
    assert applied == ["ended"]
    assert json.loads(ended._path.read_text()) == {"version": 1, "hosts": {}}
    first = HostIndex(tmp_path / "first" / "index.json", load=False)
    rec = _record(boundary="local")
    first.fenced_launch("s1", None, replacement=rec)
    assert launch_identity(HostIndex(first._path).admit("s1")) == launch_identity(rec)


def test_admit_fails_closed_when_this_process_lost_its_launch_root(tmp_path: Path) -> None:
    """A deleted root is no proof of "no launch" for a launch this process indexed."""
    root = tmp_path / "hosts"
    index = HostIndex(root / "index.json", load=False)
    index.register(_record(boundary="local"))
    for path in sorted(root.iterdir()):
        path.unlink()
    root.rmdir()
    with pytest.raises(HostIndexFenceError) as raised:
        index.admit("s1")
    assert raised.value.reason == "read"
    assert index.get("s1") is not None
    assert not root.exists()


@pytest.mark.asyncio
async def test_resume_on_an_absent_root_proceeds_and_creates_no_storage(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Resume admission reads an absent root as "no launch" without creating it."""
    root = tmp_path / "absent-hosts"
    _resume_rig(session_manager, monkeypatch, root)
    with pytest.raises(_Respawned):
        await session_manager.resume_session("s1")
    assert not root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("heal", ["graceful-exit", "first-launch"])
async def test_a_root_without_an_index_pends_resume_until_a_writer_seeds_it(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, heal: str,
) -> None:
    """The upgrade case: an older build created the root but never an index.

    A missing index in an existing root is not known to be empty, so resume
    reports pending ``read`` instead of spawning beside a launch it cannot
    see, and the read writes no index. The state heals at the first writer:
    a graceful exit's claim release or the first provisioned launch.
    """
    root = tmp_path / "legacy-hosts"
    root.mkdir()
    _resume_rig(session_manager, monkeypatch, root)
    with pytest.raises(LaunchFencePendingError) as raised:
        await session_manager.resume_session("s1")
    assert raised.value.reason == "read"
    assert not (root / "index.json").exists()
    index = session_manager._host_index
    if heal == "graceful-exit":
        index.release_all("outgoing-generation")
    else:
        other = replace(_record("other-launch", boundary="local"), session_id="s2")
        index.fenced_launch("s2", None, replacement=other)
    with pytest.raises(_Respawned):
        await session_manager.resume_session("s1")


@pytest.mark.asyncio
async def test_a_refused_reap_is_no_failed_liveness_reattach(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """4819015371: the liveness pass keeps a refused reap out of failure accounting.

    The refusal is pending, not a failed attach: it is neither counted toward
    dormancy (which can stop the session, landing on the replacement) nor
    allowed to abort the pass for the remaining sessions.
    """
    manager = session_manager
    target = SpawnTarget(type="local", project="p", cwd=str(tmp_path))
    session, old, fire, calls = _setup(manager, monkeypatch, "superseded", "local", target=target)
    manager._host_index.register(replace(old, created_at=time.time()))
    session.status = SessionStatus.IDLE
    session.background_recovery_enabled = True
    session.event_log = MagicMock()
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    _reattach_mocks(monkeypatch, fire, raise_after=False)
    noted = AsyncMock()
    monkeypatch.setattr(manager, "_note_disconnected_reattach_failure", noted)
    assert await manager.recover_disconnected_hosts() == 0
    fire.check()
    noted.assert_not_awaited()
    assert calls.calls == []


# -- process and handle teardown never runs under the index lock --------------------


def _track_lock(manager: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    index = manager._host_index
    original = index._locked_index
    state = {"depth": 0}

    @contextmanager
    def tracked(*args: object, **kwargs: object) -> Iterator[None]:
        with original(*args, **kwargs):
            state["depth"] += 1
            try:
                yield
            finally:
                state["depth"] -= 1

    monkeypatch.setattr(index, "_locked_index", tracked)
    return state


def _track_teardown(
    manager: Any, monkeypatch: pytest.MonkeyPatch, state: dict[str, int],
) -> list[tuple[str, bool]]:
    seen: list[tuple[str, bool]] = []
    original = manager._kill_launch_handles_sync

    def kill_handles(fwd: Any, relays: tuple[Any, ...]) -> None:
        seen.append(("handles", state["depth"] > 0))
        original(fwd, relays)

    def kill_pid(*_args: object, **_kwargs: object) -> None:
        seen.append(("kill_pid", state["depth"] > 0))

    monkeypatch.setattr(manager, "_kill_launch_handles_sync", kill_handles)
    monkeypatch.setattr("agent_remote_driver.session_host.osutil.kill_pid", kill_pid)
    return seen


async def _teardown_reap(manager: Any, session: Any, old: HostRecord) -> None:
    async with launch_lock_scope(session):
        await manager._reap_launch(old, "test")


async def _teardown_settle_exited(manager: Any, session: Any, old: HostRecord) -> None:
    client = _old_client()
    session.client = client
    await manager._settle_exited_host_client(session, old, client)


async def _teardown_remote_launch(manager: Any, session: Any, old: HostRecord) -> None:
    async with launch_lock_scope(session):
        await manager._reap_remote_launch(session, old)


async def _teardown_end_container(manager: Any, session: Any, old: HostRecord) -> None:
    await manager._end_session_owned("s1")


TEARDOWNS: dict[str, tuple[str, Callable[..., Awaitable[None]], set[str]]] = {
    "reap_host_record_codespace": ("codespace", _teardown_reap, {"handles"}),
    "reap_host_record_local": ("local", _teardown_reap, {"kill_pid"}),
    "settle_exited_host_client": ("codespace", _teardown_settle_exited, {"handles"}),
    "reap_remote_launch": ("codespace", _teardown_remote_launch, {"handles"}),
    "end_session_container_removed": ("container", _teardown_end_container, {"handles"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(TEARDOWNS))
async def test_teardown_runs_only_after_the_index_lock_is_released(
    session_manager: Any, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    boundary, run, kinds = TEARDOWNS[name]
    target = {
        "local": _local(),
        "container": SpawnTarget(
            type="container", project="p", cwd="/w",
            container={"authoritative_identity_removed": True},
        ),
    }.get(boundary)
    session, old, _fire, _calls = _setup(
        session_manager, monkeypatch, "superseded", boundary, target=target,
    )
    relay = _Handle()
    if boundary != "local":
        session_manager._forwards["s1"] = _Handle()
        session_manager._relays["s1"] = [relay]
    monkeypatch.setattr(session_manager, "_remote_reap_far_side", AsyncMock(return_value=True))
    state = _track_lock(session_manager, monkeypatch)
    seen = _track_teardown(session_manager, monkeypatch, state)
    await run(session_manager, session, old)
    assert seen and all(held is False for _kind, held in seen), seen
    assert kinds <= {k for k, _held in seen}
    if boundary != "local":
        assert "s1" not in session_manager._forwards
        assert relay.touched
