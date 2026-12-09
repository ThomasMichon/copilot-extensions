"""Tests for the session owner task: sequencing, replies, self-sends and exit."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.session_launch_lock import (
    SessionLaunchLock,
    detached_context,
    launch_lock_held,
    launch_lock_scope,
)
from agent_bridge.session_owner.context import acting_task, current_step, mark_step
from agent_bridge.session_owner.inbox import Envelope, EnvelopeState, Inbox
from agent_bridge.session_owner.messages import (
    Command,
    CommandKind,
    CommandRefused,
    DoubleSettleError,
    Event,
    EventKind,
    Generations,
    InboxClosed,
    Message,
    OwnerGone,
    SelfSendError,
)
from agent_bridge.session_owner.owner import (
    OWNER_ENDED,
    OWNER_FAILED,
    SHUTTING_DOWN,
    STOPPING,
    SessionOwner,
)
from agent_bridge.session_state import _hydrating, hydrating

Handler = Callable[[SessionOwner, Message], Awaitable[Any]]

K = CommandKind
GENS = Generations(launch_gen=1, turn_gen=2)


class Script:
    """A step function that records each message and runs its kind's handler."""

    def __init__(self, **handlers: Handler) -> None:
        self.ran: list[tuple[str, Any]] = []
        self.handlers = handlers

    async def __call__(self, owner: SessionOwner, message: Message) -> Any:
        self.ran.append((message.kind.value, message.payload))
        handler = self.handlers.get(message.kind.value)
        if handler is None:
            return message.payload
        return await handler(owner, message)

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.ran]


async def until(predicate: Callable[[], bool], *, turns: int = 200) -> None:
    for _ in range(turns):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


def held(gate: asyncio.Event, entered: asyncio.Event | None = None) -> Handler:
    """A handler that waits for ``gate``, setting ``entered`` once it starts."""

    async def handler(owner: SessionOwner, message: Message) -> Any:
        if entered is not None:
            entered.set()
        await gate.wait()
        return message.payload

    return handler


def never_at_rest() -> bool:
    return False


def reply_of(envelope: Envelope) -> asyncio.Future[Any]:
    assert envelope.reply is not None, "an event has no reply"
    return envelope.reply


def task_of(owner: SessionOwner) -> asyncio.Task[None]:
    assert owner.task is not None, "the owner has not started"
    return owner.task


# -- sequencing and replies ---------------------------------------------------


@pytest.mark.asyncio
async def test_commands_run_in_order_and_settle_their_replies() -> None:
    script = Script()
    exits: list[SessionOwner] = []
    owner = SessionOwner("s", step=script)
    owner.start(on_exit=exits.append)
    first = owner.enqueue(Command(K.SUBMIT, "a"))
    second = owner.enqueue(Command(K.INSPECT, "b"))

    assert second.seq > first.seq
    assert await reply_of(first) == "a"
    assert await reply_of(second) == "b"
    assert script.ran == [("submit", "a"), ("inspect", "b")]
    await task_of(owner)
    assert owner.exited == OWNER_ENDED
    assert exits == [owner]


@pytest.mark.asyncio
async def test_steps_of_one_session_never_interleave() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    script = Script(submit=held(gate, entered))
    owner = SessionOwner("s", step=script)
    owner.start()
    first = owner.enqueue(Command(K.SUBMIT, "a"))
    second = owner.enqueue(Command(K.INSPECT, "b"))
    await entered.wait()
    await asyncio.sleep(0)

    assert script.kinds() == ["submit"]
    gate.set()
    await asyncio.gather(reply_of(first), reply_of(second))
    assert script.kinds() == ["submit", "inspect"]


@pytest.mark.asyncio
async def test_a_command_error_settles_its_reply_and_the_owner_goes_on() -> None:
    async def fail(owner: SessionOwner, message: Message) -> Any:
        raise ValueError("bad submit")

    owner = SessionOwner("s", step=Script(submit=fail))
    owner.start()
    failed = owner.enqueue(Command(K.SUBMIT))
    after = owner.enqueue(Command(K.INSPECT, "ok"))

    with pytest.raises(ValueError, match="bad submit"):
        await reply_of(failed)
    assert await reply_of(after) == "ok"


@pytest.mark.asyncio
async def test_a_step_that_cancels_itself_cancels_its_reply() -> None:
    async def cancel(owner: SessionOwner, message: Message) -> Any:
        raise asyncio.CancelledError

    owner = SessionOwner("s", step=Script(submit=cancel))
    owner.start()
    envelope = owner.enqueue(Command(K.SUBMIT))
    await until(lambda: reply_of(envelope).done())

    assert reply_of(envelope).cancelled()
    await task_of(owner)
    assert owner.exited == OWNER_ENDED


@pytest.mark.asyncio
async def test_a_reply_settles_exactly_once() -> None:
    reply = asyncio.get_running_loop().create_future()
    envelope = Inbox().put(Command(K.SUBMIT), reply=reply, now=0.0)
    envelope.settle("done")

    with pytest.raises(DoubleSettleError):
        envelope.settle("again")
    assert reply.result() == "done"


# -- sweeping -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("swept", "sweeper"), [
    (K.START, K.STOP),
    (K.SUBMIT, K.STOP),
    (K.RESYNC, K.STOP),
    (K.RESUME, K.END),
    (K.HANDOFF, K.STOP),
    (K.SUBMIT, K.SHUTDOWN),
])
async def test_a_command_that_ends_the_session_sweeps_queued_ones(
    swept: CommandKind, sweeper: CommandKind,
) -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    script = Script(inspect=held(gate, entered))
    owner = SessionOwner("s", step=script)
    owner.start()
    busy = owner.enqueue(Command(K.INSPECT))
    await entered.wait()
    overtaken = owner.enqueue(Command(swept))
    ending = owner.enqueue(Command(sweeper))
    gate.set()

    with pytest.raises(CommandRefused) as refused:
        await reply_of(overtaken)
    assert refused.value.reason == STOPPING
    await asyncio.gather(reply_of(busy), reply_of(ending))
    assert script.kinds() == ["inspect", sweeper.value]


@pytest.mark.asyncio
async def test_ending_reports_a_queued_or_running_command_that_ends_the_session() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    stop_gate, stopping = asyncio.Event(), asyncio.Event()
    script = Script(inspect=held(gate, entered), stop=held(stop_gate, stopping))
    owner = SessionOwner("s", step=script)
    owner.start()
    owner.enqueue(Command(K.INSPECT))
    await entered.wait()
    owner.enqueue(Command(K.INTERRUPT))
    assert not owner.ending()
    stop = owner.enqueue(Command(K.STOP))
    assert owner.ending()
    gate.set()
    await stopping.wait()
    assert owner.ending()
    stop_gate.set()
    await reply_of(stop)
    assert not owner.ending()


@pytest.mark.asyncio
async def test_interrupt_does_not_sweep() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    script = Script(inspect=held(gate, entered))
    owner = SessionOwner("s", step=script)
    owner.start()
    owner.enqueue(Command(K.INSPECT))
    await entered.wait()
    submit = owner.enqueue(Command(K.SUBMIT))
    interrupt = owner.enqueue(Command(K.INTERRUPT))
    gate.set()

    await asyncio.gather(reply_of(submit), reply_of(interrupt))
    assert script.kinds() == ["inspect", "submit", "interrupt"]


@pytest.mark.asyncio
async def test_a_queued_command_can_be_withdrawn_unless_it_ends_the_session() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    script = Script(inspect=held(gate, entered))
    owner = SessionOwner("s", step=script)
    owner.start()
    owner.enqueue(Command(K.INSPECT))
    await entered.wait()
    submit = owner.enqueue(Command(K.SUBMIT))
    stop = owner.enqueue(Command(K.STOP))

    assert owner.withdraw(submit)
    assert submit.state is EnvelopeState.WITHDRAWN
    assert reply_of(submit).cancelled()
    assert not owner.withdraw(stop)
    gate.set()
    await reply_of(stop)
    assert script.kinds() == ["inspect", "stop"]


@pytest.mark.asyncio
async def test_a_dequeued_command_cannot_be_withdrawn() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    owner = SessionOwner("s", step=Script(submit=held(gate, entered)))
    owner.start()
    submit = owner.enqueue(Command(K.SUBMIT, "kept"))
    await entered.wait()

    assert not owner.withdraw(submit)
    gate.set()
    assert await reply_of(submit) == "kept"


# -- self-sends -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_step_sending_its_own_owner_a_command_fails_loudly() -> None:
    async def resend(owner: SessionOwner, message: Message) -> Any:
        owner.enqueue(Command(K.INSPECT))

    owner = SessionOwner("s", step=Script(submit=resend))
    owner.start()
    envelope = owner.enqueue(Command(K.SUBMIT))

    with pytest.raises(SelfSendError, match="own running step"):
        await reply_of(envelope)


@pytest.mark.asyncio
async def test_a_child_task_of_the_step_is_part_of_it() -> None:
    async def child(owner: SessionOwner) -> None:
        owner.enqueue(Command(K.INSPECT))

    async def resend(owner: SessionOwner, message: Message) -> Any:
        await asyncio.wait_for(child(owner), timeout=5)

    owner = SessionOwner("s", step=Script(submit=resend))
    owner.start()
    envelope = owner.enqueue(Command(K.SUBMIT))

    with pytest.raises(SelfSendError):
        await reply_of(envelope)


@pytest.mark.asyncio
async def test_a_detached_task_and_an_event_are_not_self_sends() -> None:
    sent: list[asyncio.Task[Any]] = []

    async def detached(owner: SessionOwner) -> Any:
        return owner.enqueue(Command(K.INSPECT, "detached"))

    async def spawn(owner: SessionOwner, message: Message) -> Any:
        owner.enqueue(Event(EventKind.TIMER_FIRED, "event"))
        task = detached_context().run(asyncio.get_running_loop().create_task, detached(owner))
        sent.append(task)
        await task

    script = Script()
    script.handlers["submit"] = spawn
    owner = SessionOwner("s", step=script)
    owner.start()
    await reply_of(owner.enqueue(Command(K.SUBMIT)))

    later = sent[0].result()
    assert await reply_of(later) == "detached"
    assert script.ran[1:] == [("timer_fired", "event"), ("inspect", "detached")]


@pytest.mark.asyncio
async def test_a_task_left_by_an_earlier_step_may_send_commands() -> None:
    release, entered = asyncio.Event(), asyncio.Event()
    late: list[Any] = []

    async def leftover(owner: SessionOwner) -> None:
        await release.wait()
        late.append(owner.enqueue(Command(K.INSPECT, "late")))

    async def spawn(owner: SessionOwner, message: Message) -> Any:
        asyncio.get_running_loop().create_task(leftover(owner))

    async def busy(owner: SessionOwner, message: Message) -> Any:
        entered.set()
        release.set()
        await until(lambda: bool(late))

    owner = SessionOwner("s", step=Script(submit=spawn, resync=busy))
    owner.start()
    owner.enqueue(Command(K.SUBMIT))
    resync = owner.enqueue(Command(K.RESYNC))
    await reply_of(resync)

    assert await reply_of(late[0]) == "late"


# -- exit -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_event_step_fails_the_owner_and_its_queue() -> None:
    failures: list[BaseException] = []
    exits: list[str | None] = []
    gate = asyncio.Event()

    async def boom(owner: SessionOwner, message: Message) -> Any:
        await gate.wait()
        raise ValueError("lost outcome")

    owner = SessionOwner(
        "s", step=Script(turn_finished=boom), at_rest=never_at_rest,
        on_failure=lambda o, exc: failures.append(exc),
    )
    owner.start(on_exit=lambda o: exits.append(o.exited))
    owner.enqueue(Event(EventKind.TURN_FINISHED))
    queued = owner.enqueue(Command(K.SUBMIT))
    gate.set()

    with pytest.raises(ValueError, match="lost outcome"):
        await task_of(owner)
    with pytest.raises(OwnerGone) as gone:
        await reply_of(queued)
    assert gone.value.reason == OWNER_FAILED
    assert [str(exc) for exc in failures] == ["lost outcome"]
    assert exits == [OWNER_FAILED]
    with pytest.raises(InboxClosed):
        owner.enqueue(Command(K.SUBMIT))


@pytest.mark.asyncio
async def test_a_cancelled_event_step_fails_the_owner() -> None:
    async def cancel(owner: SessionOwner, message: Message) -> Any:
        raise asyncio.CancelledError

    owner = SessionOwner("s", step=Script(timer_fired=cancel))
    owner.start()
    owner.enqueue(Event(EventKind.TIMER_FIRED))

    with pytest.raises(RuntimeError, match="was cancelled"):
        await task_of(owner)
    assert owner.exited == OWNER_FAILED


@pytest.mark.asyncio
async def test_a_cancelled_owner_fails_its_running_and_queued_commands() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    owner = SessionOwner("s", step=Script(submit=held(gate, entered)))
    owner.start()
    running = owner.enqueue(Command(K.SUBMIT))
    queued = owner.enqueue(Command(K.INSPECT))
    await entered.wait()
    task_of(owner).cancel()

    for envelope in (running, queued):
        with pytest.raises(OwnerGone) as gone:
            await reply_of(envelope)
        assert gone.value.reason == OWNER_ENDED
    with pytest.raises(asyncio.CancelledError):
        await task_of(owner)


@pytest.mark.asyncio
async def test_an_owner_cancelled_before_it_starts_still_closes() -> None:
    exits: list[SessionOwner] = []
    owner = SessionOwner("s", step=Script())
    owner.start(on_exit=exits.append)
    queued = owner.enqueue(Command(K.SUBMIT))
    task_of(owner).cancel()

    with pytest.raises(OwnerGone):
        await reply_of(queued)
    assert exits == [owner]
    assert owner.exited == OWNER_ENDED


@pytest.mark.asyncio
async def test_an_owner_stays_until_the_session_is_at_rest() -> None:
    settled = False
    owner = SessionOwner("s", step=Script(), at_rest=lambda: settled)
    owner.start()
    await reply_of(owner.enqueue(Command(K.SUBMIT)))
    await asyncio.sleep(0)
    assert not task_of(owner).done()

    settled = True
    owner.enqueue(Event(EventKind.TIMER_FIRED))
    await task_of(owner)
    assert owner.exited == OWNER_ENDED


@pytest.mark.asyncio
async def test_a_withdrawal_wakes_an_idle_owner_to_retire() -> None:
    settled = False
    script = Script()
    owner = SessionOwner("s", step=script, at_rest=lambda: settled)
    owner.start()
    await reply_of(owner.enqueue(Command(K.INSPECT)))
    await asyncio.sleep(0)

    settled = True
    assert owner.withdraw(owner.enqueue(Command(K.SUBMIT)))
    await task_of(owner)
    assert script.kinds() == ["inspect"]


@pytest.mark.asyncio
async def test_after_shutdown_commands_are_refused_and_effects_finish() -> None:
    effect_gate = asyncio.Event()

    async def work() -> str:
        await effect_gate.wait()
        return "done"

    async def launch(owner: SessionOwner, message: Message) -> Any:
        owner.start_effect("probe", work(), gens=GENS, to_event=lambda outcome: None)

    owner = SessionOwner("s", step=Script(start=launch), at_rest=never_at_rest)
    owner.start()
    await reply_of(owner.enqueue(Command(K.START)))
    await reply_of(owner.enqueue(Command(K.SHUTDOWN)))
    refused = owner.enqueue(Command(K.SUBMIT))

    with pytest.raises(CommandRefused) as error:
        await reply_of(refused)
    assert error.value.reason == SHUTTING_DOWN
    assert not task_of(owner).done()
    effect_gate.set()
    await task_of(owner)
    assert owner.exited == OWNER_ENDED


# -- context --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_owner_inherits_nothing_from_its_creator() -> None:
    seen: list[tuple[bool, bool]] = []
    session = SimpleNamespace(_lifecycle_lock=SessionLaunchLock())

    async def look(owner: SessionOwner, message: Message) -> Any:
        seen.append((launch_lock_held(session), _hydrating.get()))
        return current_step()

    owner = SessionOwner("s", step=Script(inspect=look))
    async with launch_lock_scope(session):
        with hydrating():
            assert launch_lock_held(session)
            owner.start()
            envelope = owner.enqueue(Command(K.INSPECT))
    mark = await reply_of(envelope)

    assert seen == [(False, False)]
    assert mark == (owner, envelope.seq)


def test_detached_context_clears_the_step_mark() -> None:
    context = contextvars.copy_context()
    context.run(mark_step, object(), 1)

    assert context.run(current_step) is not None
    assert context.run(lambda: detached_context().run(current_step)) is None


@pytest.mark.asyncio
async def test_a_command_step_runs_in_a_copy_of_its_callers_context() -> None:
    seen: list[tuple[bool, bool, object]] = []
    session = SimpleNamespace(_lifecycle_lock=SessionLaunchLock())

    async def look(owner: SessionOwner, message: Message) -> Any:
        seen.append((launch_lock_held(session), _hydrating.get(), acting_task()))
        return current_step()

    owner = SessionOwner("s", step=Script(inspect=look))
    owner.start()
    async with launch_lock_scope(session):
        with hydrating():
            command = Command(
                K.INSPECT, context=contextvars.copy_context(), origin=asyncio.current_task(),
            )
            envelope = owner.enqueue(command)
            mark = await reply_of(envelope)

    assert seen == [(True, True, asyncio.current_task())]
    assert mark == (owner, envelope.seq)
    assert current_step() is None
    assert acting_task() is asyncio.current_task()


@pytest.mark.asyncio
async def test_a_step_another_step_waits_on_cannot_send_back_to_it() -> None:
    async def relay(owner: SessionOwner, message: Message) -> Any:
        command = Command(K.INSPECT, a, context=contextvars.copy_context())
        return await reply_of(b.enqueue(command))

    async def send_back(owner: SessionOwner, message: Message) -> Any:
        message.payload.enqueue(Command(K.RESYNC))

    a = SessionOwner("a", step=Script(submit=relay), at_rest=never_at_rest)
    b = SessionOwner("b", step=Script(inspect=send_back), at_rest=never_at_rest)
    a.start()
    b.start()

    with pytest.raises(SelfSendError, match="session a"):
        await reply_of(a.enqueue(Command(K.SUBMIT)))


# -- snapshot -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_snapshot_shows_the_running_step_and_queue() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    owner = SessionOwner(
        "s", step=Script(submit=held(gate, entered)), describe=lambda: "running",
    )
    owner.start()
    owner.enqueue(Command(K.SUBMIT))
    owner.enqueue(Command(K.INSPECT))
    await entered.wait()

    snapshot = owner.snapshot()
    assert snapshot.state == "running"
    assert snapshot.inbox_depth == 1
    assert snapshot.step is not None and snapshot.step[0] == "submit"
    assert snapshot.oldest_reply_age is not None
    gate.set()


@pytest.mark.asyncio
async def test_the_snapshot_counts_the_running_steps_reply() -> None:
    gate, entered = asyncio.Event(), asyncio.Event()
    owner = SessionOwner("s", step=Script(submit=held(gate, entered)))
    owner.start()
    owner.enqueue(Command(K.SUBMIT))
    await entered.wait()

    snapshot = owner.snapshot()
    assert snapshot.inbox_depth == 0
    assert snapshot.oldest_reply_age is not None  # a wedged step with nothing queued
    gate.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("no description"), asyncio.CancelledError()])
async def test_a_failing_describe_does_not_strand_a_reply(
    caplog: pytest.LogCaptureFixture, error: BaseException,
) -> None:
    def broken() -> str:
        raise error

    caplog.set_level(logging.ERROR)
    owner = SessionOwner("s", step=Script(), describe=broken)
    owner.start()

    assert await reply_of(owner.enqueue(Command(K.SUBMIT, "ok"))) == "ok"
    assert any("describe for session owner" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_at_rest_check_raising_cancelled_error_fails_the_owner() -> None:
    failures: list[BaseException] = []

    def broken() -> bool:
        raise asyncio.CancelledError

    owner = SessionOwner(
        "s", step=Script(), at_rest=broken, on_failure=lambda o, exc: failures.append(exc),
    )
    owner.start()
    assert await reply_of(owner.enqueue(Command(K.SUBMIT, "ok"))) == "ok"

    with pytest.raises(RuntimeError, match="at_rest") as raised:
        await asyncio.wait_for(task_of(owner), 5)
    assert isinstance(raised.value.__cause__, asyncio.CancelledError)
    assert owner.exited == OWNER_FAILED
    assert failures == [raised.value]


@pytest.mark.asyncio
async def test_failure_and_exit_callbacks_raising_cancelled_error_keep_the_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def cancel(*args: Any) -> None:
        raise asyncio.CancelledError

    async def boom(owner: SessionOwner, message: Message) -> Any:
        raise ValueError("lost outcome")

    caplog.set_level(logging.ERROR)
    owner = SessionOwner("s", step=Script(turn_finished=boom), on_failure=cancel)
    owner.start(on_exit=cancel)
    owner.enqueue(Event(EventKind.TURN_FINISHED))

    with pytest.raises(ValueError, match="lost outcome"):
        await asyncio.wait_for(task_of(owner), 5)
    assert owner.exited == OWNER_FAILED
    messages = [r.getMessage() for r in caplog.records]
    assert any("on_failure for session owner" in m for m in messages)
    assert any("on_exit for session owner" in m for m in messages)
