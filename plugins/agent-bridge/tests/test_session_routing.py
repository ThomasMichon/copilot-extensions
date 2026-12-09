"""Routing per-session manager operations through the session owner (R3b)."""

from __future__ import annotations

import ast
import asyncio
import inspect
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from agent_bridge import app_lifecycle, session_state
from agent_bridge.session_launch_lock import bounded
from agent_bridge.session_manager import DaemonDrainingError
from agent_bridge.session_owner.context import acting_task
from agent_bridge.session_owner.owner import current_owner
from agent_bridge.session_routing import (
    CommandKind,
    OperationStopped,
    _SessionRoutingMixin,
    preempting,
    routed,
)

if TYPE_CHECKING:
    from agent_bridge.session_manager import Session

SOURCE = Path(__file__).resolve().parents[1] / "src" / "agent_bridge"

# The routed handlers, and the launch code their preemptible regions run.
ROUTED_MODULES = (
    "session_start.py",
    "session_resume.py",
    "session_prompts.py",
    "session_lifecycle.py",
    "session_handoff.py",
    "session_host_connection.py",
    "session_host_launch_custody.py",
    "session_routing.py",
)


class _Lock:
    def __init__(self) -> None:
        self.held = False

    def held_in_context(self) -> bool:
        return self.held


class Manager(_SessionRoutingMixin):
    def __init__(self) -> None:
        self._sessions: dict[str, Any] = {}
        self.log: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}

    def _resolve_ref(self, ref: str) -> str | None:
        return None

    def gate(self, name: str) -> asyncio.Event:
        return self.gates.setdefault(name, asyncio.Event())

    @routed(CommandKind.SUBMIT)
    async def submit(self, session_id: str, name: str, *, region: bool = False) -> Any:
        self.log.append(f"{name}:start")
        try:
            if region:
                await preempting(self.gate(name).wait())
            else:
                await self.gate(name).wait()
        finally:
            self.log.append(f"{name}:end")
        return current_owner(), acting_task()

    @routed(CommandKind.RESYNC)
    async def resync(self, session_id: str) -> Any:
        return await self.submit(session_id, "nested", region=False)

    @routed(CommandKind.STOP)
    async def stop(self, session_id: str) -> str:
        self.log.append("stop")
        return "stopped"

    @routed(CommandKind.INTERRUPT)
    async def interrupt(self, session_id: str) -> Any:
        self.log.append("interrupt")
        return current_owner()

    @routed(CommandKind.RESUME)
    async def late_region(self, session_id: str, operation: Any) -> Any:
        await self.gate("late").wait()
        return await preempting(operation)


async def until(predicate: Any) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


async def queued(manager: Manager, sid: str, count: int) -> None:
    await until(lambda: len(manager._owners().get_or_create(sid)._inbox.queued()) == count)


@pytest.mark.asyncio
async def test_operations_on_one_session_run_one_at_a_time_as_owner_steps() -> None:
    manager = Manager()
    first = asyncio.create_task(manager.submit("s", "a"))
    second = asyncio.create_task(manager.submit("s", "b"))
    other = asyncio.create_task(manager.submit("t", "c"))
    await until(lambda: "a:start" in manager.log and "c:start" in manager.log)
    assert "b:start" not in manager.log

    manager.gate("b").set()
    manager.gate("c").set()
    await other
    assert "b:start" not in manager.log
    manager.gate("a").set()
    owner, caller = await first
    await second
    assert manager.log.index("a:end") < manager.log.index("b:start")
    assert owner.session_id == "s"
    assert caller is first  # the step acts for the task that called it


@pytest.mark.asyncio
async def test_an_operation_its_own_step_calls_runs_inline() -> None:
    manager = Manager()
    manager.gate("nested").set()

    owner, caller = await bounded(manager.resync("s"), 5)

    assert owner.session_id == "s"
    assert caller is asyncio.current_task()


@pytest.mark.asyncio
async def test_a_caller_holding_the_session_lock_runs_inline() -> None:
    manager = Manager()
    lock = _Lock()
    lock.held = True
    manager._sessions["s"] = SimpleNamespace(_lifecycle_lock=lock, _turn_start_lock=_Lock())
    manager.gate("a").set()

    owner, caller = await manager.submit("s", "a")

    assert owner is None
    assert caller is asyncio.current_task()
    assert manager._owner_registry is None or manager._owner_registry.peek("s") is None


@pytest.mark.asyncio
async def test_stop_preempts_a_launch_region() -> None:
    manager = Manager()
    submit = asyncio.create_task(manager.submit("s", "a", region=True))
    await until(lambda: "a:start" in manager.log)

    assert await asyncio.wait_for(manager.stop("s"), 5) == "stopped"
    with pytest.raises(OperationStopped, match="stopping"):
        await submit
    assert manager.log == ["a:start", "a:end", "stop"]


@pytest.mark.asyncio
async def test_an_interrupt_runs_beside_a_running_launch_unless_a_command_is_queued() -> None:
    manager = Manager()
    running = asyncio.create_task(manager.submit("s", "a"))
    await until(lambda: "a:start" in manager.log)

    # Decided against the running Submit at once, not after its launch.
    assert await asyncio.wait_for(manager.interrupt("s"), 5) is None
    assert manager.log == ["a:start", "interrupt"]

    waiting = asyncio.create_task(manager.submit("s", "b"))
    await queued(manager, "s", 1)
    interrupt = asyncio.create_task(manager.interrupt("s"))
    await queued(manager, "s", 2)  # behind "b": it never overtakes a queued Submit
    manager.gate("a").set()
    manager.gate("b").set()
    await running
    await waiting
    owner = await interrupt
    assert owner is not None and owner.session_id == "s"
    assert manager.log[-2:] == ["b:end", "interrupt"]


@pytest.mark.asyncio
async def test_stop_supersedes_a_queued_operation_and_waits_out_a_running_one() -> None:
    manager = Manager()
    running = asyncio.create_task(manager.submit("s", "a"))
    await until(lambda: "a:start" in manager.log)
    waiting = asyncio.create_task(manager.submit("s", "b"))
    await queued(manager, "s", 1)
    stop = asyncio.create_task(manager.stop("s"))
    await queued(manager, "s", 2)

    manager.gate("a").set()
    await running  # outside a region: not preempted
    assert await stop == "stopped"
    with pytest.raises(OperationStopped):
        await waiting
    assert "b:start" not in manager.log


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_a_stop_for_a_session_removed_while_it_was_queued_does_nothing(replace: bool) -> None:
    def entry() -> Any:
        return SimpleNamespace(_lifecycle_lock=_Lock(), _turn_start_lock=_Lock())

    manager = Manager()
    manager._sessions["s"] = entry()
    running = asyncio.create_task(manager.submit("s", "a"))
    await until(lambda: "a:start" in manager.log)
    stop = asyncio.create_task(manager.stop("s"))
    await queued(manager, "s", 1)
    if replace:
        manager._sessions["s"] = entry()
    else:
        del manager._sessions["s"]

    manager.gate("a").set()
    await running
    assert await stop is None
    assert "stop" not in manager.log


@pytest.mark.asyncio
async def test_a_region_entered_after_stop_was_queued_refuses_and_closes_its_operation() -> None:
    manager = Manager()

    async def launch() -> str:
        return "launched"

    inner = launch()
    operation = bounded(inner, timeout=5)
    step = asyncio.create_task(manager.late_region("s", operation))
    await until(lambda: manager._owners().get_or_create("s")._running is not None)
    stop = asyncio.create_task(manager.stop("s"))
    await queued(manager, "s", 1)
    manager.gate("late").set()

    with pytest.raises(OperationStopped):
        await step
    # The wrapper's own argument is closed too, so it never warns "never awaited".
    assert inspect.getcoroutinestate(operation) == inspect.CORO_CLOSED
    assert inspect.getcoroutinestate(inner) == inspect.CORO_CLOSED
    assert await stop == "stopped"


@pytest.mark.asyncio
async def test_a_cancelled_caller_cancels_its_step_and_waits_for_the_cleanup() -> None:
    manager = Manager()
    call = asyncio.create_task(manager.submit("s", "a"))
    await until(lambda: "a:start" in manager.log)

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert manager.log == ["a:start", "a:end"]


@pytest.mark.asyncio
async def test_shutdown_refuses_later_operations_and_reports_stragglers(
    caplog: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_lifecycle, "_OWNER_SHUTDOWN_SECONDS", 0.05)
    manager = Manager()
    running = asyncio.create_task(manager.submit("s", "a"))
    await until(lambda: "a:start" in manager.log)
    app = SimpleNamespace(state=SimpleNamespace(session_manager=manager))

    with caplog.at_level(logging.WARNING, logger=app_lifecycle.__name__):
        await app_lifecycle._shutdown_session_owners(app)  # type: ignore[arg-type]

    assert any("still running" in record.getMessage() for record in caplog.records)
    with pytest.raises(DaemonDrainingError):
        await manager.submit("t", "b")
    manager.gate("a").set()
    await running
    assert await manager.shutdown_owners(1.0) == []


@pytest.mark.asyncio
async def test_shutdown_without_owners_is_a_no_op() -> None:
    assert await Manager().shutdown_owners(0.1) == []
    await app_lifecycle._shutdown_session_owners(SimpleNamespace(state=SimpleNamespace()))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_turn_started_by_a_step_is_an_owner_effect_outside_the_step() -> None:
    manager = Manager()
    session = cast("Session", SimpleNamespace(session_id="s"))
    seen: dict[str, Any] = {}
    release = asyncio.Event()

    async def turn() -> None:
        owner = manager._owners().peek("s")
        seen["effect"] = owner is not None and owner.in_effect()
        seen["step"] = current_owner()
        await release.wait()

    @routed(CommandKind.SUBMIT)
    async def start_turn(self: Manager, session_id: str) -> asyncio.Task[None]:
        return self._start_turn_task(session, turn())

    task = await start_turn(manager, "s")
    await until(lambda: "effect" in seen)
    owner = manager._owners().peek("s")

    assert task.get_name() == "turn:s"
    assert seen == {"effect": True, "step": None}
    assert owner is not None and owner.effect_in_flight("turn")
    release.set()
    await task

    unowned = cast("Session", SimpleNamespace(session_id="u"))
    plain = manager._start_turn_task(unowned, asyncio.sleep(0))
    assert manager._owners().peek("u") is None
    await plain


@pytest.mark.asyncio
async def test_a_bounded_wait_that_expires_on_a_task_queued_behind_the_step_is_logged(
    caplog: Any,
) -> None:
    manager = Manager()
    session = SimpleNamespace(session_id="s")
    blocked = asyncio.create_task(manager.submit("s", "a"))
    await until(lambda: "a:start" in manager.log)
    behind = asyncio.create_task(manager.submit("s", "b"))
    await queued(manager, "s", 1)

    with caplog.at_level(logging.WARNING, logger="agent_bridge.session_routing"):
        manager._note_wait_expired(session, behind, "stop")  # type: ignore[arg-type]
        manager._note_wait_expired(session, blocked, "stop")  # type: ignore[arg-type]

    assert [r.getMessage() for r in caplog.records] == [
        "Session s stop gave up waiting for its turn task, which waits on a "
        "command queued behind it",
    ]
    manager.gate("a").set()
    manager.gate("b").set()
    await asyncio.gather(blocked, behind)


@pytest.mark.asyncio
async def test_bounded_times_out_in_the_calling_task() -> None:
    caller = asyncio.current_task()
    seen: list[Any] = []

    async def operation() -> None:
        seen.append(asyncio.current_task())
        await asyncio.Event().wait()

    with pytest.raises(TimeoutError):
        await bounded(operation(), 0.01)
    assert seen == [caller]


def test_lifespan_observes_session_writes_and_restores_the_check() -> None:
    manager = Manager()
    app = SimpleNamespace(state=SimpleNamespace(session_manager=manager))
    before = session_state.install_write_check(session_state.on_loop_thread)
    try:
        with app_lifecycle._observed_session_writes(app):  # type: ignore[arg-type]
            installed = session_state.install_write_check(session_state.on_loop_thread)
            session_state.install_write_check(installed)
            assert installed is not session_state.on_loop_thread
            assert installed(object()) == "outside an event loop thread"  # base still decides
        assert session_state.install_write_check(before) is session_state.on_loop_thread
    finally:
        session_state.install_write_check(before)


def _wait_for_calls(tree: ast.AST) -> list[int]:
    return [
        node.lineno for node in ast.walk(tree)
        if (
            isinstance(node, ast.Attribute) and node.attr == "wait_for"
            and isinstance(node.value, ast.Name) and node.value.id == "asyncio"
        ) or (
            isinstance(node, ast.ImportFrom) and node.module == "asyncio"
            and any(alias.name == "wait_for" for alias in node.names)
        )
    ]


@pytest.mark.parametrize("module", ROUTED_MODULES)
def test_routed_handlers_never_bound_with_asyncio_wait_for(module: str) -> None:
    """On 3.11 ``asyncio.wait_for`` runs its awaitable in a child task.

    A Stop that preempts a region after a ``wait_for`` timeout already
    cancelled that child ends the step while the child still cleans up beside
    the next step; the owner's cancel-once guard sees only cancellations
    pending on the step's own task. Use ``bounded`` or ``deadline_scope``.
    """
    tree = ast.parse((SOURCE / module).read_text(encoding="utf-8"))

    assert _wait_for_calls(tree) == [], f"{module} uses asyncio.wait_for"


def test_the_wait_for_scan_finds_a_call_and_an_import() -> None:
    assert _wait_for_calls(ast.parse("import asyncio\nasyncio.wait_for(x, 1)\n")) == [2]
    assert _wait_for_calls(ast.parse("from asyncio import sleep, wait_for\n")) == [1]
