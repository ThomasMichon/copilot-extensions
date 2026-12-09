"""Tests for a session owner's effects and the preemption of its running step."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import Any

import pytest

from agent_bridge.session_owner.effects import EffectOutcome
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
from agent_bridge.session_owner.context import current_step
from agent_bridge.session_owner.owner import (
    OWNER_FAILED,
    STOPPING,
    SessionOwner,
    current_owner,
    step_preemptible,
)

from test_session_owner import Script, held, never_at_rest, reply_of, task_of, until

K = CommandKind
GENS = Generations(launch_gen=3, turn_gen=7)


def as_event(outcome: EffectOutcome) -> Event:
    return Event(EventKind.INSPECT_RESULT, outcome, outcome.gens)


# -- effects --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_effect_is_registered_before_it_first_runs() -> None:
    started: list[bool] = []
    checks: list[tuple[bool, bool, bool]] = []

    async def work() -> None:
        started.append(True)

    async def launch(owner: SessionOwner, message: Message) -> Any:
        task = owner.start_effect("init", work(), gens=GENS, to_event=lambda outcome: None)
        checks.append((bool(started), owner.effect_in_flight("init"), owner.owns(task)))
        return task

    owner = SessionOwner("s", step=Script(start=launch))
    owner.start()
    task = await reply_of(owner.enqueue(Command(K.START)))
    await task

    assert checks == [(False, True, True)]
    assert not owner.effect_in_flight("init")
    assert not owner.owns(task)


@pytest.mark.asyncio
async def test_every_effect_outcome_comes_back_as_an_event() -> None:
    hang = asyncio.Event()

    async def succeed() -> str:
        return "ready"

    async def fail() -> str:
        raise ValueError("init failed")

    async def stall() -> str:
        await hang.wait()
        return "never"

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("ok", succeed(), gens=GENS, to_event=as_event)
        owner.start_effect("error", fail(), gens=GENS, to_event=as_event)
        return owner.start_effect("cancel", stall(), gens=GENS, to_event=as_event)

    script = Script()
    script.handlers["start"] = launch
    owner = SessionOwner("s", step=script, at_rest=never_at_rest)
    owner.start()
    stalled = await reply_of(owner.enqueue(Command(K.START)))
    stalled.cancel()
    await until(lambda: len(script.ran) == 4)

    outcomes = {payload.kind: payload for kind, payload in script.ran[1:]}
    assert outcomes["ok"].result == "ready"
    assert str(outcomes["error"].error) == "init failed"
    assert outcomes["cancel"].cancelled
    assert {outcome.gens for outcome in outcomes.values()} == {GENS}
    task_of(owner).cancel()


@pytest.mark.asyncio
async def test_an_effect_holds_its_owner_until_it_finishes() -> None:
    gate = asyncio.Event()

    async def work() -> None:
        await gate.wait()

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("reap", work(), gens=GENS, to_event=lambda outcome: None)

    owner = SessionOwner("s", step=Script(start=launch))
    owner.start()
    await reply_of(owner.enqueue(Command(K.START)))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task_of(owner).done()
    assert [snap[0] for snap in owner.snapshot().effects] == ["reap"]

    gate.set()
    await task_of(owner)


@pytest.mark.asyncio
async def test_an_effect_finishing_after_its_owner_exits_is_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()

    async def work() -> str:
        await gate.wait()
        return "late"

    async def launch(owner: SessionOwner, message: Message) -> Any:
        return owner.start_effect("reattach", work(), gens=GENS, to_event=as_event)

    caplog.set_level(logging.WARNING)
    owner = SessionOwner("s", step=Script(start=launch), at_rest=never_at_rest)
    owner.start()
    effect = await reply_of(owner.enqueue(Command(K.START)))
    task_of(owner).cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_of(owner)

    gate.set()
    assert await effect == "late"
    await asyncio.sleep(0)
    assert any("dropped inspect_result event" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_outcome_that_cannot_become_an_event_fails_the_owner() -> None:
    failures: list[BaseException] = []

    async def work() -> None:
        return None

    def broken(outcome: EffectOutcome) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=GENS, to_event=broken)

    owner = SessionOwner(
        "s", step=Script(start=launch), at_rest=never_at_rest,
        on_failure=lambda o, exc: failures.append(exc),
    )
    owner.start()
    await reply_of(owner.enqueue(Command(K.START)))

    with pytest.raises(KeyError):
        await task_of(owner)
    assert owner.exited == OWNER_FAILED
    assert len(failures) == 1


@pytest.mark.asyncio
async def test_an_outcome_that_cannot_become_an_event_fails_the_owner_during_a_step() -> None:
    failures: list[BaseException] = []
    effect_gate, step_gate, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancelled: list[bool] = []

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: EffectOutcome) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=GENS, to_event=broken)

    async def submit(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        try:
            await step_gate.wait()  # never set: only the owner's failure ends this step
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    owner = SessionOwner(
        "s", step=Script(start=launch, submit=submit), at_rest=never_at_rest,
        on_failure=lambda o, exc: failures.append(exc),
    )
    owner.start()
    await reply_of(owner.enqueue(Command(K.START)))
    running = owner.enqueue(Command(K.SUBMIT))
    queued = owner.enqueue(Command(K.INSPECT))
    await entered.wait()
    effect_gate.set()

    with pytest.raises(KeyError):
        await asyncio.wait_for(task_of(owner), 5)
    assert owner.exited == OWNER_FAILED
    assert len(failures) == 1
    for envelope in (running, queued):
        with pytest.raises(OwnerGone) as gone:
            await reply_of(envelope)
        assert gone.value.reason == OWNER_FAILED
    await until(lambda: cancelled == [True])


@pytest.mark.asyncio
async def test_a_converter_raising_cancelled_error_fails_the_owner() -> None:
    failures: list[BaseException] = []
    effect_gate, step_gate, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work() -> None:
        await effect_gate.wait()

    def broken(outcome: EffectOutcome) -> Event:
        raise asyncio.CancelledError

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("inspect", work(), gens=GENS, to_event=broken)

    owner = SessionOwner(
        "s", step=Script(start=launch, submit=held(step_gate, entered)),
        at_rest=never_at_rest, on_failure=lambda o, exc: failures.append(exc),
    )
    owner.start()
    await reply_of(owner.enqueue(Command(K.START)))
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    effect_gate.set()

    with pytest.raises(RuntimeError, match="was cancelled") as raised:
        await asyncio.wait_for(task_of(owner), 5)
    assert isinstance(raised.value.__cause__, asyncio.CancelledError)
    assert owner.exited == OWNER_FAILED
    assert failures == [raised.value]
    with pytest.raises(OwnerGone) as gone:
        await reply_of(running)
    assert gone.value.reason == OWNER_FAILED


@pytest.mark.asyncio
async def test_an_outcome_that_cannot_become_an_event_after_exit_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()

    async def work() -> None:
        await gate.wait()

    def broken(outcome: EffectOutcome) -> Event:
        raise KeyError("no event for this outcome")

    async def launch(owner: SessionOwner, message: Message) -> Any:
        return owner.start_effect("reattach", work(), gens=GENS, to_event=broken)

    caplog.set_level(logging.ERROR)
    owner = SessionOwner("s", step=Script(start=launch), at_rest=never_at_rest)
    owner.start()
    effect = await reply_of(owner.enqueue(Command(K.START)))
    task_of(owner).cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_of(owner)

    gate.set()
    await effect
    await asyncio.sleep(0)
    lost = [r for r in caplog.records if "could not become an event" in r.getMessage()]
    assert len(lost) == 1
    assert lost[0].exc_info is not None and isinstance(lost[0].exc_info[1], KeyError)


@pytest.mark.asyncio
async def test_an_effect_started_in_a_given_context_belongs_to_its_owner() -> None:
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="")
    seen: list[tuple[str, object, bool, bool]] = []

    async def grandchild(owner: SessionOwner) -> bool:
        return owner.in_effect()

    async def work(owner: SessionOwner) -> None:
        nested = await asyncio.create_task(grandchild(owner))
        seen.append((marker.get(), current_step(), owner.in_effect(), nested))

    async def launch(owner: SessionOwner, message: Message) -> Any:
        assert not owner.in_effect()
        marker.set("caller")
        return owner.start_effect("turn", work(owner), context=contextvars.copy_context())

    owner = SessionOwner("s", step=Script(submit=launch))
    owner.start()
    task = await reply_of(owner.enqueue(Command(K.SUBMIT)))
    await task

    assert seen == [("caller", None, True, True)]
    assert not owner.in_effect()


# -- preemption -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_cancels_a_step_inside_a_preemptible_region() -> None:
    entered = asyncio.Event()
    cleaned: list[bool] = []

    async def submit(owner: SessionOwner, message: Message) -> Any:
        try:
            with owner.preemptible():
                entered.set()
                await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    script = Script(submit=submit)
    owner = SessionOwner("s", step=script)
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    stop = owner.enqueue(Command(K.STOP))

    with pytest.raises(CommandRefused) as refused:
        await reply_of(running)
    assert refused.value.reason == STOPPING
    await reply_of(stop)
    assert cleaned == [True]
    assert script.kinds() == ["submit", "stop"]


@pytest.mark.asyncio
async def test_a_region_entered_after_stop_was_queued_refuses_to_start() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    reached: list[bool] = []

    async def submit(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        await gate.wait()  # outside any region: Stop cannot cancel this part
        with owner.preemptible():
            reached.append(True)

    owner = SessionOwner("s", step=Script(submit=submit))
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    owner.enqueue(Command(K.END))
    await asyncio.sleep(0)
    assert not reply_of(running).done()
    gate.set()

    with pytest.raises(CommandRefused, match=STOPPING):
        await reply_of(running)
    assert reached == []


@pytest.mark.asyncio
async def test_a_step_that_outlives_its_preemption_enters_no_further_region() -> None:
    entered = asyncio.Event()
    result: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    trace: list[str] = []

    async def submit(owner: SessionOwner, message: Message) -> Any:
        with owner.preemptible():
            entered.set()
            # On Python 3.11 wait_for absorbs a cancellation that lands as its
            # future completes, so the step carries on past the region.
            trace.append(await asyncio.wait_for(result, 5))
        with owner.preemptible():
            trace.append("second region")

    owner = SessionOwner("s", step=Script(submit=submit))
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    result.set_result("first region")
    stop = owner.enqueue(Command(K.STOP))

    with pytest.raises(CommandRefused, match=STOPPING):
        await reply_of(running)
    await reply_of(stop)
    assert "second region" not in trace


@pytest.mark.asyncio
async def test_a_preempted_step_that_absorbs_the_cancellation_is_still_stopping() -> None:
    entered = asyncio.Event()

    async def submit(owner: SessionOwner, message: Message) -> Any:
        try:
            with owner.preemptible():
                entered.set()
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The single region's cancellation is absorbed; the step returns normally.
            return "carried on"

    owner = SessionOwner("s", step=Script(submit=submit))
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    stop = owner.enqueue(Command(K.STOP))

    with pytest.raises(CommandRefused, match=STOPPING):
        await reply_of(running)
    await reply_of(stop)


@pytest.mark.asyncio
async def test_a_second_sweeping_command_does_not_interrupt_the_cleanup() -> None:
    entered, cleaning, gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
    trace: list[str] = []

    async def submit(owner: SessionOwner, message: Message) -> Any:
        with owner.preemptible():
            try:
                entered.set()
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await gate.wait()  # cleanup still inside the region
                trace.append("cleaned")
                raise

    script = Script(submit=submit)
    owner = SessionOwner("s", step=script)
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    owner.enqueue(Command(K.STOP))
    await cleaning.wait()
    owner.enqueue(Command(K.END))
    owner.enqueue(Command(K.SHUTDOWN))
    for _ in range(5):
        await asyncio.sleep(0)
    assert script.kinds() == ["submit"]
    gate.set()

    with pytest.raises(CommandRefused, match=STOPPING):
        await reply_of(running)
    assert trace == ["cleaned"]
    await asyncio.wait_for(task_of(owner), 5)


@pytest.mark.asyncio
async def test_interrupt_does_not_preempt() -> None:
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def submit(owner: SessionOwner, message: Message) -> Any:
        with owner.preemptible():
            entered.set()
            await gate.wait()
        return "finished"

    owner = SessionOwner("s", step=Script(submit=submit))
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    interrupt = owner.enqueue(Command(K.INTERRUPT))
    await asyncio.sleep(0)
    gate.set()

    assert await reply_of(running) == "finished"
    await reply_of(interrupt)


@pytest.mark.asyncio
async def test_only_a_swept_step_has_preemptible_regions() -> None:
    async def inspect(owner: SessionOwner, message: Message) -> Any:
        with owner.preemptible():
            pass

    owner = SessionOwner("s", step=Script(inspect=inspect))
    owner.start()

    with pytest.raises(RuntimeError, match="inspect step is not preemptible"):
        await reply_of(owner.enqueue(Command(K.INSPECT)))
    with pytest.raises(RuntimeError, match="outside this owner's running step"):
        with owner.preemptible():
            pass


@pytest.mark.asyncio
async def test_stop_does_not_cancel_a_non_swept_step() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    owner = SessionOwner("s", step=Script(inspect=held(gate, entered)))
    owner.start()
    running = owner.enqueue(Command(K.INSPECT, "handed"))
    await entered.wait()
    stop = owner.enqueue(Command(K.STOP))
    await asyncio.sleep(0)
    gate.set()

    assert await reply_of(running) == "handed"
    await reply_of(stop)


@pytest.mark.asyncio
async def test_step_preemptible_enters_the_region_only_where_stop_may_cancel() -> None:
    entered = asyncio.Event()
    outside: list[bool] = []

    async def body() -> str:
        with step_preemptible():
            entered.set()
            await asyncio.Event().wait()
        return "unreachable"

    async def submit(owner: SessionOwner, message: Message) -> Any:
        assert current_owner() is owner
        return await body()

    async def inspect(owner: SessionOwner, message: Message) -> Any:
        outside.append(owner.preemptible_here())
        with step_preemptible():
            return "ran unchanged"

    owner = SessionOwner(
        "s", step=Script(submit=submit, inspect=inspect), at_rest=never_at_rest,
    )
    owner.start()
    assert await reply_of(owner.enqueue(Command(K.INSPECT))) == "ran unchanged"
    with step_preemptible():
        assert current_owner() is None
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    stop = owner.enqueue(Command(K.STOP))

    with pytest.raises(CommandRefused, match=STOPPING):
        await reply_of(running)
    await reply_of(stop)
    assert outside == [False]


@pytest.mark.asyncio
async def test_a_child_task_of_a_step_runs_its_region_body_unpreemptibly() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()

    async def child() -> str:
        with step_preemptible():
            entered.set()
            await gate.wait()
        return "child finished"

    async def submit(owner: SessionOwner, message: Message) -> Any:
        return await asyncio.create_task(child())

    owner = SessionOwner("s", step=Script(submit=submit))
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    await entered.wait()
    stop = owner.enqueue(Command(K.STOP))
    await asyncio.sleep(0)
    gate.set()

    assert await reply_of(running) == "child finished"
    await reply_of(stop)
