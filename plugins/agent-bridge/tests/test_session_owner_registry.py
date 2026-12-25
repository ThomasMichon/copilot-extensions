"""Tests for the session owner registry and the owner-only session write check."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.session_launch_lock import deadline_scope, detached_context
from agent_bridge.session_owner.messages import (
    Command,
    CommandKind,
    CommandRefused,
    Event,
    EventKind,
    Generations,
    Message,
    OwnerGone,
)
from agent_bridge.session_owner.owner import (
    OWNER_ENDED,
    OWNER_FAILED,
    SHUTTING_DOWN,
    STOPPING,
    SessionOwner,
)
from agent_bridge.session_owner.registry import OwnerRegistry
from agent_bridge.session_owner.write_check import NO_OWNER, OUTSIDE_OWNER, owner_write_check
from agent_bridge.session_state import WriteCheck, install_write_check, publish

from test_session_owner import Script, held, never_at_rest, reply_of, task_of, until

K = CommandKind


def registry_of(script: Script, **options: Any) -> OwnerRegistry:
    return OwnerRegistry(lambda sid: SessionOwner(sid, step=script, **options))


# -- registry -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_live_owner_per_session_and_a_fresh_one_after_it_retires() -> None:
    registry = registry_of(Script())
    first = registry.get_or_create("a")

    assert registry.get_or_create("a") is first
    assert registry.get_or_create("b") is not first
    assert await registry.call("a", Command(K.INSPECT, 1)) == 1
    await task_of(first)
    assert registry.get("a") is None

    second = registry.get_or_create("a")
    assert second is not first
    assert registry.peek("a") is second


@pytest.mark.asyncio
async def test_an_exiting_owner_only_removes_its_own_entry() -> None:
    registry = registry_of(Script(), at_rest=never_at_rest)
    first = registry.get_or_create("a")
    task_of(first).cancel()
    await asyncio.wait({task_of(first)})
    second = registry.get_or_create("a")

    registry._forget(first)  # a late exit callback of the old owner
    assert registry.peek("a") is second
    task_of(second).cancel()


@pytest.mark.asyncio
async def test_post_fails_over_from_a_closed_inbox() -> None:
    script = Script()
    registry = registry_of(script, at_rest=never_at_rest)
    stale = registry.get_or_create("a")
    stale._inbox.close("retiring")  # closed, but its exit has not run yet

    envelope = registry.post("a", Command(K.SUBMIT, "fresh"))
    assert await reply_of(envelope) == "fresh"
    fresh = registry.peek("a")
    assert fresh is not None and fresh is not stale
    await asyncio.wait_for(task_of(stale), 1)  # a closed inbox ends its owner; no busy loop
    assert registry.peek("a") is fresh
    task_of(fresh).cancel()


@pytest.mark.asyncio
async def test_post_queues_an_event_without_a_reply() -> None:
    script = Script()
    registry = registry_of(script)
    envelope = registry.post("a", Event(EventKind.TIMER_FIRED, "tick"))

    assert envelope.reply is None
    owner = registry.peek("a")
    assert owner is not None
    await task_of(owner)
    assert script.ran == [("timer_fired", "tick")]


@pytest.mark.asyncio
async def test_call_takes_commands_only() -> None:
    registry = registry_of(Script())

    with pytest.raises(TypeError):
        await registry.call("a", Event(EventKind.TIMER_FIRED))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_caller_cancelled_while_queued_withdraws_its_command() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    script = Script(inspect=held(gate, entered))
    registry = registry_of(script)
    busy = asyncio.create_task(registry.call("a", Command(K.INSPECT)))
    await entered.wait()
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await asyncio.sleep(0)
    caller.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller
    gate.set()
    await busy
    assert script.kinds() == ["inspect"]


@pytest.mark.asyncio
async def test_a_caller_cancelled_after_dequeue_does_not_cancel_the_step() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    finished: list[bool] = []

    async def submit(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        await gate.wait()
        finished.append(True)

    registry = registry_of(Script(submit=submit))
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    gate.set()
    owner = registry.peek("a")
    assert owner is not None
    await task_of(owner)
    assert finished == [True]


@pytest.mark.asyncio
async def test_shutdown_returns_stragglers_without_cancelling_them() -> None:
    gate = asyncio.Event()

    async def work() -> None:
        await gate.wait()

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("reap", work(), gens=Generations(), to_event=lambda outcome: None)

    script = Script(start=launch)
    registry = registry_of(script, at_rest=never_at_rest)
    await registry.call("slow", Command(K.START))
    await registry.call("quick", Command(K.INSPECT))
    quick = registry.peek("quick")

    stragglers = await registry.shutdown(timeout=0.05)
    assert [owner.session_id for owner in stragglers] == ["slow"]
    assert quick is not None and task_of(quick).done()
    assert script.kinds().count("shutdown") == 2

    with pytest.raises(CommandRefused) as refused:
        registry.get_or_create("new")
    assert refused.value.reason == SHUTTING_DOWN
    with pytest.raises(CommandRefused, match=SHUTTING_DOWN):
        await registry.call("slow", Command(K.SUBMIT))

    gate.set()
    slow_task = task_of(stragglers[0])
    assert slow_task is not None
    await slow_task


@pytest.mark.asyncio
async def test_no_replacement_runs_beside_a_failed_owners_step_cleanup() -> None:
    effect_gate, cleanup_gate = asyncio.Event(), asyncio.Event()
    entered, cleaning = asyncio.Event(), asyncio.Event()
    trace: list[str] = []

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: Any) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=Generations(), to_event=broken)

    async def submit(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await cleanup_gate.wait()
            trace.append("cleaned")
            raise

    async def inspect(owner: SessionOwner, message: Message) -> Any:
        trace.append("inspect")
        return message.payload

    registry = registry_of(
        Script(start=launch, submit=submit, inspect=inspect), at_rest=never_at_rest,
    )
    await registry.call("a", Command(K.START))
    failed = registry.peek("a")
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await entered.wait()
    effect_gate.set()

    with pytest.raises(OwnerGone) as gone:
        await asyncio.wait_for(caller, 5)  # the reply fails before the cleanup ends
    assert gone.value.reason == OWNER_FAILED
    await cleaning.wait()
    with pytest.raises(OwnerGone) as refused:
        await registry.call("a", Command(K.INSPECT, 1))
    assert refused.value.reason == OWNER_FAILED
    assert registry.peek("a") is failed
    assert failed is not None and failed.snapshot().step is not None

    cleanup_gate.set()
    await until(lambda: registry.peek("a") is None)
    assert await registry.call("a", Command(K.INSPECT, 2)) == 2
    assert trace == ["cleaned", "inspect"]
    fresh = registry.peek("a")
    assert fresh is not None and fresh is not failed
    task_of(fresh).cancel()


@pytest.mark.asyncio
async def test_shutdown_joins_a_cancelled_step_still_cleaning_up() -> None:
    entered, cleanup_gate = asyncio.Event(), asyncio.Event()

    async def submit(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await cleanup_gate.wait()
            raise

    registry = registry_of(Script(submit=submit), at_rest=never_at_rest)
    envelope = registry.post("a", Command(K.SUBMIT))
    await entered.wait()
    owner = registry.peek("a")
    assert owner is not None
    task_of(owner).cancel()
    await asyncio.wait({task_of(owner)})
    assert owner.exited == OWNER_ENDED and owner.lingering_step is not None
    with pytest.raises(OwnerGone):
        await reply_of(envelope)

    assert await registry.shutdown(timeout=0.05) == [owner]
    cleanup_gate.set()
    await until(lambda: registry.peek("a") is None)
    assert owner.lingering_step is None


@pytest.mark.asyncio
async def test_shutdown_joins_a_cleanup_that_starts_during_its_wait() -> None:
    effect_gate, cleanup_gate = asyncio.Event(), asyncio.Event()
    entered, cleaning = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: Any) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=Generations(), to_event=broken)

    async def submit(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await cleanup_gate.wait()
            raise

    registry = registry_of(Script(start=launch, submit=submit), at_rest=never_at_rest)
    await registry.call("a", Command(K.START))
    owner = registry.peek("a")
    assert owner is not None
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await entered.wait()
    shutdown = asyncio.create_task(registry.shutdown(timeout=5))
    for _ in range(5):
        await asyncio.sleep(0)

    effect_gate.set()  # the owner fails while shutdown waits, leaving the Submit cleaning up
    with pytest.raises(OwnerGone):
        await caller
    await cleaning.wait()
    await asyncio.wait({task_of(owner)})
    for _ in range(5):
        await asyncio.sleep(0)
    assert not shutdown.done()

    cleanup_gate.set()
    assert await asyncio.wait_for(shutdown, 5) == []
    assert owner.lingering_step is None


@pytest.mark.asyncio
async def test_an_owner_failure_does_not_cancel_a_preempted_steps_cleanup_again() -> None:
    effect_gate, cleanup_gate = asyncio.Event(), asyncio.Event()
    entered, cleaning = asyncio.Event(), asyncio.Event()
    trace: list[str] = []

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: Any) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=Generations(), to_event=broken)

    async def submit(owner: SessionOwner, message: Message) -> Any:
        with owner.preemptible():
            try:
                entered.set()
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await cleanup_gate.wait()  # the preemption's cleanup, still in the region
                trace.append("cleaned")
                raise

    registry = registry_of(Script(start=launch, submit=submit), at_rest=never_at_rest)
    await registry.call("a", Command(K.START))
    owner = registry.peek("a")
    assert owner is not None
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await entered.wait()
    stop = registry.post("a", Command(K.STOP))
    await cleaning.wait()

    effect_gate.set()  # the owner fails while the preempted step is cleaning up
    with pytest.raises(OwnerGone):
        await asyncio.wait_for(caller, 5)
    with pytest.raises(OwnerGone):
        await reply_of(stop)
    await asyncio.wait({task_of(owner)})
    assert owner.lingering_step is not None
    with pytest.raises(OwnerGone):
        await registry.call("a", Command(K.INSPECT, 1))

    cleanup_gate.set()
    await until(lambda: registry.peek("a") is None)
    assert trace == ["cleaned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupter", ["stop", "owner failure"])
async def test_a_step_timeout_cleanup_is_not_cancelled_again(interrupter: str) -> None:
    effect_gate, cleanup_gate = asyncio.Event(), asyncio.Event()
    cleaning = asyncio.Event()
    trace: list[str] = []

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: Any) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=Generations(), to_event=broken)

    async def submit(owner: SessionOwner, message: Message) -> Any:
        with owner.preemptible():
            try:
                async with deadline_scope(asyncio.get_running_loop().time()):
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cleaning.set()
                        await cleanup_gate.wait()  # the step's own timeout's cleanup
                        trace.append("cleaned")
                        raise
            except TimeoutError:
                trace.append("timed out")
                return "timed out"

    async def stop(owner: SessionOwner, message: Message) -> Any:
        trace.append("stop")

    registry = registry_of(Script(start=launch, submit=submit, stop=stop), at_rest=never_at_rest)
    await registry.call("a", Command(K.START))
    owner = registry.peek("a")
    assert owner is not None
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await cleaning.wait()
    if interrupter == "stop":
        stop_reply = reply_of(registry.post("a", Command(K.STOP)))
    else:
        effect_gate.set()
    for _ in range(5):
        await asyncio.sleep(0)  # let the interruption reach the step
    assert trace == []

    cleanup_gate.set()
    if interrupter == "stop":
        with pytest.raises(CommandRefused) as refused:
            await asyncio.wait_for(caller, 5)
        assert refused.value.reason == STOPPING  # a preempted step's reply is unchanged
        await asyncio.wait_for(stop_reply, 5)
        assert trace == ["cleaned", "timed out", "stop"]
    else:
        with pytest.raises(OwnerGone):
            await asyncio.wait_for(caller, 5)
        await until(lambda: registry.peek("a") is None)
        assert trace == ["cleaned", "timed out"]
    effect_gate.set()


def test_the_registry_belongs_to_one_loop() -> None:
    registry = registry_of(Script())

    async def use() -> None:
        registry.get("a")

    asyncio.run(use())
    with pytest.raises(RuntimeError, match="another event loop"):
        asyncio.run(use())


# -- write check ----------------------------------------------------------------


def session(sid: str = "a") -> SimpleNamespace:
    return SimpleNamespace(session_id=sid, status="idle", client=None, _prompt_task=None)


@pytest.mark.asyncio
async def test_the_write_check_admits_the_step_its_children_and_effects() -> None:
    reasons: dict[str, str | None] = {}

    async def child(check: WriteCheck) -> str | None:
        return check(session())

    async def effect(check: Any) -> None:
        reasons["effect"] = check(session())

    async def submit(owner: SessionOwner, message: Message) -> Any:
        check = message.payload
        reasons["step"] = check(session())
        reasons["child"] = await asyncio.create_task(child(check))
        detached = detached_context().run(asyncio.get_running_loop().create_task, child(check))
        reasons["detached"] = await detached
        task = owner.start_effect("inspect", effect(check), gens=Generations(),
                                  to_event=lambda outcome: None)
        await task

    registry = registry_of(Script(submit=submit))
    check = owner_write_check(registry)
    await registry.call("a", Command(K.SUBMIT, check))

    assert reasons == {"step": None, "child": None, "detached": OUTSIDE_OWNER, "effect": None}


@pytest.mark.asyncio
async def test_the_write_check_flags_writes_outside_the_owner() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    registry = registry_of(Script(submit=held(gate, entered)))
    check = owner_write_check(registry)

    assert check(session("none")) == NO_OWNER
    caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
    await entered.wait()
    assert check(session("a")) == OUTSIDE_OWNER
    gate.set()
    await caller

    off_loop: list[str | None] = []
    thread = threading.Thread(target=lambda: off_loop.append(check(session("a"))))
    thread.start()
    thread.join()
    assert off_loop == ["outside an event loop thread"]


@pytest.mark.asyncio
async def test_installed_it_refuses_writes_from_outside_the_owner_in_strict_mode() -> None:
    written: list[str] = []

    async def submit(owner: SessionOwner, message: Message) -> Any:
        target = message.payload
        publish(target, status="running")
        written.append(target.status)

    registry = registry_of(Script(submit=submit))
    previous = install_write_check(owner_write_check(registry))
    try:
        target = session("a")
        await registry.call("a", Command(K.SUBMIT, target))
        await until(lambda: registry.peek("a") is None)
        with pytest.raises(RuntimeError, match="with no session owner"):
            publish(target, status="stopped")
    finally:
        install_write_check(previous)
    assert written == ["running"]
    assert target.status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_by", ["failure", "cancellation"])
async def test_an_exited_owners_step_can_still_write_during_its_cleanup(exit_by: str) -> None:
    effect_gate, cleanup_gate = asyncio.Event(), asyncio.Event()
    entered, cleaning = asyncio.Event(), asyncio.Event()
    trace: list[str] = []
    target = session("a")

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: Any) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=Generations(), to_event=broken)

    async def child() -> None:
        publish(target, client=None)
        trace.append("child wrote")

    async def submit(owner: SessionOwner, message: Message) -> Any:
        publish(target, status="running")
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await cleanup_gate.wait()
            publish(target, status="stopped")  # the cleanup's write, after the owner exited
            await asyncio.create_task(child())
            try:
                with owner.preemptible():
                    trace.append("entered a region")
            except asyncio.CancelledError:
                trace.append("region refused")
            trace.append("released")  # the resource release that follows the write
            raise

    registry = registry_of(Script(start=launch, submit=submit), at_rest=never_at_rest)
    previous = install_write_check(owner_write_check(registry))
    try:
        await registry.call("a", Command(K.START))
        owner = registry.peek("a")
        assert owner is not None
        caller = asyncio.create_task(registry.call("a", Command(K.SUBMIT)))
        await entered.wait()
        if exit_by == "failure":
            effect_gate.set()
        else:
            task_of(owner).cancel()
        with pytest.raises((OwnerGone, asyncio.CancelledError)):
            await asyncio.wait_for(caller, 5)
        await cleaning.wait()
        await asyncio.wait({task_of(owner)})
        assert owner.exited is not None and owner.lingering_step is not None
        assert owner_write_check(registry)(session("a")) == NO_OWNER  # not the step

        cleanup_gate.set()
        await until(lambda: registry.peek("a") is None)
        with pytest.raises(RuntimeError, match="with no session owner"):
            publish(target, status="idle")
    finally:
        effect_gate.set()
        install_write_check(previous)
    assert trace == ["child wrote", "region refused", "released"]
    assert target.status == "stopped"


@pytest.mark.asyncio
async def test_a_step_can_wait_for_a_reply_from_another_session() -> None:
    async def relay(owner: SessionOwner, message: Message) -> Any:
        return await registry.call("b", Command(K.INSPECT, "from b"))

    registry = registry_of(Script(submit=relay))

    assert await registry.call("a", Command(K.SUBMIT)) == "from b"
    await until(lambda: len(registry) == 0)
