"""Every exit from an ssh-manager boundary obeys ``redact_diagnostics``.

Under the policy, an exception leaving an establish, settle, teardown,
refresh, cancel, stop, close, launch or process cleanup is re-raised as a
:class:`RedactedSSHConnectionError` naming only its stage and the original
type, with its chain cut; a background task's failure (a proxy connection,
its cleanup, a relay cleanup or monitor, an abandoned process cleanup) is
retrieved and logged value-free instead of reaching asyncio's "exception was
never retrieved" report. :class:`asyncio.CancelledError` passes through
unchanged, and a failed teardown still surfaces. With the policy off, the
original exception leaves as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import sys
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

import ssh_manager.forward as forward_mod
import ssh_manager.process as process_mod
import ssh_manager.relay_channel as relay_mod
from ssh_manager import proxy
from ssh_manager.config_sources import SSHConfig
from ssh_manager.forward import LocalForward
from ssh_manager.process import register_process_cleanup, run_process_cleanup
from ssh_manager.redaction import (
    LivePolicy,
    RedactedSSHConnectionError,
    RedactedSSHLaunchError,
    redacted_body,
    redacted_call,
)
from ssh_manager.relay_channel import SupervisedRelayForward, _SettleResult, _VenueStopped

SECRET = "sk-SECRETexit0123456789"
HOST = "secret-exit-host.example"
REMOTE = "secret-exit-loopback"

Run = Callable[[pytest.MonkeyPatch, bool], Awaitable[None]]


class _Proc:
    def __init__(self) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        self.stderr = None

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int | None:
        return self.returncode


def _config() -> SSHConfig:
    return SSHConfig(host_alias=HOST, user=f"user-{SECRET}")


def _boom(where: str) -> RuntimeError:
    return RuntimeError(f"{where} failed for {HOST} via {REMOTE}: {SECRET}")


def _raiser(where: str) -> Callable[..., Awaitable[Any]]:
    async def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise _boom(where)

    return fail


def _returns(value: Any) -> Callable[..., Awaitable[Any]]:
    async def give(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return give


# --- LocalForward -----------------------------------------------------------

def _forward(
    monkeypatch: pytest.MonkeyPatch, redact: bool, *,
    ready: Callable[..., Awaitable[Any]] | None = None,
    drain: Callable[..., Awaitable[Any]] | None = None,
    kill: Callable[..., Awaitable[Any]] | None = None,
) -> LocalForward:
    monkeypatch.setattr(forward_mod, "create_ssh_subprocess", _returns(_Proc()))
    monkeypatch.setattr(LocalForward, "_wait_ready", ready or _returns(False))
    monkeypatch.setattr(LocalForward, "_drain_stderr", staticmethod(drain or _returns("")))
    monkeypatch.setattr(LocalForward, "_kill", staticmethod(kill or _returns(None)))
    return LocalForward(
        _config(), 4100, local_port=45123, remote_host=REMOTE, redact_diagnostics=redact,
    )


async def _forward_readiness(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    await _forward(monkeypatch, redact, ready=_raiser("readiness")).establish()


async def _forward_readiness_in_handler(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    try:
        raise _boom("caller")
    except RuntimeError:
        await _forward(monkeypatch, redact, ready=_raiser("readiness")).establish()


async def _forward_stderr(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    await _forward(monkeypatch, redact, drain=_raiser("stderr drain")).establish()


async def _forward_teardown(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    forward = _forward(
        monkeypatch, redact, ready=_raiser("readiness"), kill=_raiser("teardown"),
    )
    await forward.establish()


async def _forward_refresh(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    forward = _forward(monkeypatch, redact, kill=_raiser("refresh teardown"))
    forward._proc = _Proc()  # type: ignore[assignment]
    await forward.refresh()


async def _forward_cancel(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    forward = _forward(monkeypatch, redact, kill=_raiser("cancel teardown"))
    forward._proc = _Proc()  # type: ignore[assignment]
    await forward.cancel()


async def _forward_cancelled(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    started = asyncio.Event()

    async def hang(*_args: Any) -> bool:
        started.set()
        await asyncio.Event().wait()
        return False

    forward = _forward(monkeypatch, redact, ready=hang)
    task = asyncio.ensure_future(forward.establish())
    await started.wait()
    task.cancel()
    await task


# --- SupervisedRelayForward -------------------------------------------------

def _relay(
    monkeypatch: pytest.MonkeyPatch, redact: bool, *,
    settled: Callable[..., Awaitable[Any]] | None = None,
    terminate: Callable[..., Awaitable[Any]] | None = None,
    gate: Callable[[], Awaitable[bool]] | None = None,
) -> SupervisedRelayForward:
    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", _returns(_Proc()))
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(
        SupervisedRelayForward, "_wait_settled",
        settled or _returns(_SettleResult(False, "", False)),
    )
    monkeypatch.setattr(SupervisedRelayForward, "_terminate", terminate or _returns(None))
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", _returns(None))
    monkeypatch.setattr(SupervisedRelayForward, "_kill_owned_descendants", lambda _self: 0)
    return SupervisedRelayForward(
        _config(), 41000, reconnect_gate=gate, redact_diagnostics=redact,
    )


async def _relay_settle(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    await _relay(monkeypatch, redact, settled=_raiser("settle")).establish()


async def _relay_teardown(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    await _relay(monkeypatch, redact, terminate=_raiser("teardown")).establish()


async def _relay_cancelled_teardown(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    async def cancelled(*_args: Any) -> _SettleResult:
        raise asyncio.CancelledError

    relay = _relay(monkeypatch, redact, settled=cancelled, terminate=_raiser("teardown"))
    await relay.establish()


async def _relay_start(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    await _relay(monkeypatch, redact, settled=_raiser("settle")).start()


async def _relay_stop(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    relay = _relay(monkeypatch, redact)
    monkeypatch.setattr(SupervisedRelayForward, "_cancel_process", _raiser("stop"))
    await relay.stop()


async def _relay_cleanup_task(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    relay = _relay(monkeypatch, redact, terminate=_raiser("cleanup"))
    relay._proc = _Proc()  # type: ignore[assignment]
    relay.stop_nowait()
    while relay._cleanup_tasks:
        await asyncio.sleep(0)


async def _relay_monitor_task(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    relay = _relay(monkeypatch, redact)
    monkeypatch.setattr(SupervisedRelayForward, "establish", _returns(None))
    monkeypatch.setattr(SupervisedRelayForward, "_monitor", _raiser("monitor"))
    await relay.start()
    task = relay._monitor_task
    assert task is not None
    relay._monitor_task = None
    await asyncio.wait({task})


# --- Windows proxy broker and launch ----------------------------------------

async def _drained(broker: Any) -> None:
    while broker._clients:
        await asyncio.sleep(0.01)


async def _proxy_connection_cleanup(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    cleaning = asyncio.Event()

    async def failing(_self: Any, _process: Any, _tasks: Any, writer: Any, _job: Any) -> None:
        cleaning.set()
        writer.close()
        raise _boom("proxy connection cleanup")

    monkeypatch.setattr(proxy._ProxyBroker, "_cleanup_connection", failing)
    broker = proxy._ProxyBroker([sys.executable, "-c", "pass"], None, redact_diagnostics=redact)
    port = await broker.start()
    _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(b"0" * 64)  # a wrong capability: the connection fails, then cleans up
        await writer.drain()
        # The client is registered only once the server's accept callback runs,
        # which can trail the client's connect; wait for its cleanup to start so
        # broker.close() cannot cancel the connection before it fails.
        await asyncio.wait_for(cleaning.wait(), timeout=10)
        await asyncio.wait_for(_drained(broker), timeout=10)
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()
        await broker.close()


async def _proxy_close(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    monkeypatch.setattr(proxy._ProxyBroker, "_close", _raiser("proxy close"))
    broker = proxy._ProxyBroker([sys.executable, "-c", "pass"], None, redact_diagnostics=redact)
    await broker.close()


async def _launch(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    monkeypatch.setattr(proxy, "_launch_ssh", _raiser("launch"))
    await proxy.create_ssh_subprocess("-N", HOST, config=_config(), redact_diagnostics=redact)


# --- registered process cleanup ---------------------------------------------

async def _finish_cleanup(proc: _Proc, redact: bool) -> None:
    entry = process_mod._CLEANUPS.pop(id(proc), None)
    if entry is not None and entry.task is not None:
        await asyncio.wait({entry.task})
        if not redact and not entry.task.cancelled():
            entry.task.exception()  # the default path leaves it to its owner, as before


async def _process_cleanup(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    proc = _Proc()
    register_process_cleanup(proc, _raiser("process cleanup"), redact=redact)  # type: ignore[arg-type]
    await run_process_cleanup(proc)  # type: ignore[arg-type]


async def _process_cleanup_in_handler(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    proc = _Proc()
    register_process_cleanup(proc, _raiser("process cleanup"), redact=redact)  # type: ignore[arg-type]
    try:
        raise _boom("caller")
    except RuntimeError:
        await run_process_cleanup(proc)  # type: ignore[arg-type]


def _sync_failing_close() -> Awaitable[None]:
    raise _boom("process cleanup")


async def _process_cleanup_sync(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    proc = _Proc()
    register_process_cleanup(proc, _sync_failing_close, redact=redact)  # type: ignore[arg-type]
    try:
        await run_process_cleanup(proc)  # type: ignore[arg-type]
    finally:
        process_mod._CLEANUPS.pop(id(proc), None)


async def _process_cleanup_bounded(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    proc = _Proc()
    register_process_cleanup(proc, _raiser("process cleanup"), redact=redact)  # type: ignore[arg-type]
    await run_process_cleanup(proc, timeout=5)  # type: ignore[arg-type]


async def _slow_failing_close() -> None:
    await asyncio.sleep(0.05)
    raise _boom("process cleanup")


async def _process_cleanup_abandoned(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    proc = _Proc()
    register_process_cleanup(proc, _slow_failing_close, redact=redact)  # type: ignore[arg-type]
    await run_process_cleanup(proc, timeout=0.001)  # type: ignore[arg-type]
    await _finish_cleanup(proc, redact)


async def _process_cleanup_cancelled(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    proc = _Proc()
    register_process_cleanup(proc, _slow_failing_close, redact=redact)  # type: ignore[arg-type]
    waiter = asyncio.ensure_future(run_process_cleanup(proc))  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    waiter.cancel()
    try:
        await waiter
    finally:
        await _finish_cleanup(proc, redact)


# --- the table ----------------------------------------------------------------

@dataclass(frozen=True)
class Exit:
    id: str
    run: Run
    stage: str
    caller: str = "raises"  # "raises" | "returns" | "cancelled"
    logged: str | None = None  # value-free log line expected under the policy
    redacted_type: type[RedactedSSHConnectionError] = RedactedSSHConnectionError


EXITS = [
    Exit("forward-readiness", _forward_readiness, "local forward establish"),
    Exit("forward-readiness-in-handler", _forward_readiness_in_handler, "local forward establish"),
    Exit("forward-stderr", _forward_stderr, "local forward establish"),
    Exit("forward-teardown", _forward_teardown, "local forward teardown"),
    Exit("forward-refresh", _forward_refresh, "local forward refresh"),
    Exit("forward-cancel", _forward_cancel, "local forward cancel"),
    Exit("forward-cancelled", _forward_cancelled, "", caller="cancelled"),
    Exit("relay-settle", _relay_settle, "credential relay establish"),
    Exit("relay-teardown", _relay_teardown, "credential relay establish"),
    Exit("relay-cancelled-teardown", _relay_cancelled_teardown, "credential relay establish"),
    Exit("relay-start", _relay_start, "credential relay establish"),
    Exit("relay-stop", _relay_stop, "credential relay stop"),
    Exit(
        "relay-cleanup-task", _relay_cleanup_task, "credential relay cleanup",
        caller="returns", logged="SSH credential relay cleanup failed: RuntimeError",
    ),
    Exit(
        "relay-monitor-task", _relay_monitor_task, "credential relay monitor",
        caller="returns", logged="SSH credential relay monitor failed: RuntimeError",
    ),
    Exit(
        "proxy-connection-cleanup", _proxy_connection_cleanup, "proxy connection",
        caller="returns",
        logged="SSH proxy connection failed: SSH proxy connection cleanup failed (RuntimeError)",
    ),
    Exit("proxy-close", _proxy_close, "proxy close"),
    Exit("launch", _launch, "launch", redacted_type=RedactedSSHLaunchError),
    Exit("process-cleanup", _process_cleanup, "process cleanup"),
    Exit("process-cleanup-in-handler", _process_cleanup_in_handler, "process cleanup"),
    Exit("process-cleanup-sync", _process_cleanup_sync, "process cleanup"),
    Exit("process-cleanup-bounded", _process_cleanup_bounded, "process cleanup"),
    Exit(
        "process-cleanup-abandoned", _process_cleanup_abandoned, "process cleanup",
        caller="returns", logged="SSH process cleanup failed: RuntimeError",
    ),
    Exit(
        "process-cleanup-cancelled", _process_cleanup_cancelled, "process cleanup",
        caller="cancelled", logged="SSH process cleanup failed: RuntimeError",
    ),
]


def _chain(exc: BaseException | None) -> list[BaseException]:
    seen: list[BaseException] = []
    pending = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is known for known in seen):
            continue
        seen.append(current)
        pending.extend([current.__cause__, current.__context__])
    return seen


def _exception_text(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    parts = ["".join(traceback.format_exception(exc))]
    for link in _chain(exc):
        parts.extend([str(link), repr(link)])
    return "\n".join(parts)


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append(_exception_text(record.exc_info[1]))
    return "\n".join(parts)


def _reported(reports: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for context in reports:
        parts.append(str(context.get("message")))
        parts.append(repr(context.get("future") or context.get("task")))
        parts.append(_exception_text(context.get("exception")))
    return "\n".join(parts)


def _assert_value_free(text: str) -> None:
    for value in (SECRET, HOST, REMOTE):
        assert value not in text


async def _collect() -> None:
    for _ in range(3):
        await asyncio.sleep(0)
        gc.collect()
    await asyncio.sleep(0)


@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
@pytest.mark.parametrize("exit_point", EXITS, ids=[e.id for e in EXITS])
async def test_every_exit_obeys_the_policy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    exit_point: Exit, redact: bool,
) -> None:
    loop = asyncio.get_running_loop()
    reports: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reports.append(context))
    caplog.set_level(logging.DEBUG)
    raised: BaseException | None = None
    try:
        await exit_point.run(monkeypatch, redact)
    except BaseException as exc:  # noqa: BLE001 - classified below
        raised = exc
    finally:
        await _collect()
        loop.set_exception_handler(previous)

    logs = _rendered(caplog)
    if exit_point.caller == "cancelled":
        assert type(raised) is asyncio.CancelledError  # exempt: passes through as-is
    elif exit_point.caller == "returns":
        assert raised is None
    elif redact:
        assert type(raised) is exit_point.redacted_type
        assert isinstance(raised, RedactedSSHConnectionError)
        assert raised.stage == exit_point.stage
        assert raised.error_type == "RuntimeError"
        assert raised.__cause__ is None and raised.__context__ is None
    else:
        assert not isinstance(raised, RedactedSSHConnectionError)
        assert SECRET in str(raised)

    if redact:
        _assert_value_free(_exception_text(raised))
        _assert_value_free(logs)
        _assert_value_free(_reported(reports))
        assert reports == []
        if exit_point.logged is not None:
            assert exit_point.logged in logs
    elif exit_point.logged is not None:
        assert exit_point.logged not in logs


async def test_launch_exit_keeps_its_type_for_an_inner_redacted_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inner(*_args: Any, **_kwargs: Any) -> Any:
        raise RedactedSSHConnectionError("proxy close", "OSError")

    monkeypatch.setattr(proxy, "_launch_ssh", inner)

    with pytest.raises(RedactedSSHLaunchError) as raised:
        await proxy.create_ssh_subprocess("-N", HOST, config=_config(), redact_diagnostics=True)

    assert raised.value.error_type == "OSError" and raised.value.stage == "launch"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


@pytest.mark.parametrize(("allowed", "expected"), [
    (False, _VenueStopped), (None, RedactedSSHConnectionError),
])
async def test_redacted_relay_gate_exit_keeps_its_control_flow_type(
    monkeypatch: pytest.MonkeyPatch, allowed: bool | None, expected: type[Exception],
) -> None:
    relay = _relay(
        monkeypatch, True, settled=_returns(_SettleResult(False, SECRET, True)),
        gate=_returns(True),
    )
    monkeypatch.setattr(SupervisedRelayForward, "_reconnect_allowed", _returns(allowed))
    relay._gated_establish = True

    with pytest.raises(ConnectionError) as raised:
        await relay.establish()

    assert type(raised.value) is expected
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    _assert_value_free(_exception_text(raised.value))


@pytest.mark.parametrize("raised", [RuntimeError, TimeoutError], ids=["error", "timeout"])
@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
def test_runner_shutdown_reports_an_outstanding_cleanup_value_free(
    caplog: pytest.LogCaptureFixture, redact: bool, raised: type[Exception],
) -> None:
    # asyncio.run() reports the failure of every task still pending at
    # shutdown, even one whose outcome was already retrieved, so the task body
    # itself must leave value-free.
    reports: list[dict[str, Any]] = []
    proc = _Proc()

    async def close() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # TimeoutError is a passthrough type: it keeps its type, not its values.
            raise raised(str(_boom("process cleanup"))) from None

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: reports.append(context),
        )
        register_process_cleanup(proc, close, redact=redact)  # type: ignore[arg-type]
        await run_process_cleanup(proc, timeout=0.01)  # type: ignore[arg-type]

    caplog.set_level(logging.DEBUG)
    try:
        asyncio.run(main())
    finally:
        process_mod._CLEANUPS.pop(id(proc), None)

    assert reports, "the runner reports a cleanup that fails during shutdown"
    text = _reported(reports) + "\n" + _rendered(caplog)
    if redact:
        _assert_value_free(text)
    else:
        assert SECRET in text


async def _proxy_writer_cleanup_at_shutdown(monkeypatch: pytest.MonkeyPatch, redact: bool) -> None:
    # Termination and the writer cleanup both fail once the runner cancels them.
    terminating = asyncio.Event()

    async def terminate(_process: Any) -> None:
        terminating.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise _boom("termination") from None

    async def close_writer(_writer: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise _boom("writer cleanup") from None

    monkeypatch.setattr(proxy, "terminate_ssh_process_tree", terminate)
    monkeypatch.setattr(proxy, "_close_writer", close_writer)
    broker = proxy._ProxyBroker([sys.executable, "-c", "pass"], None, redact_diagnostics=redact)
    cleanup = broker._cleanup_connection
    asyncio.get_running_loop().create_task(redacted_body(
        redact, "proxy connection cleanup", lambda: cleanup(_Proc(), [], None, None),  # type: ignore[arg-type]
    ))
    await terminating.wait()


@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
def test_runner_shutdown_never_chains_a_termination_failure_onto_the_writer_cleanup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redact: bool,
) -> None:
    # The writer cleanup is still pending at runner shutdown and fails after
    # its cancellation, while the connection cleanup, handling its own
    # termination failure, reads that outcome. The runner then reports the
    # writer task's stored exception, so reading it must never chain the
    # termination failure onto it.
    reports: list[dict[str, Any]] = []

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: reports.append(context),
        )
        await _proxy_writer_cleanup_at_shutdown(monkeypatch, redact)

    caplog.set_level(logging.DEBUG)
    asyncio.run(main())

    assert reports, "the runner reports the writer cleanup that fails during shutdown"
    text = _reported(reports) + "\n" + _rendered(caplog)
    if redact:
        _assert_value_free(text)
    else:
        assert SECRET in text


@pytest.mark.parametrize("original", [
    TimeoutError(f"timed out: {SECRET}"),
    asyncio.IncompleteReadError(SECRET.encode(), 64),
    _VenueStopped(f"stopped at {HOST}: {SECRET}"),
], ids=["timeout", "incomplete-read", "venue-stopped"])
async def test_redacted_passthrough_keeps_its_type_not_its_values(original: Exception) -> None:
    async def fail() -> None:
        try:
            raise _boom("inner")
        except RuntimeError:
            raise original  # noqa: B904 - the context must not survive either

    with pytest.raises(type(original)) as raised:
        await redacted_call(True, "passthrough", fail(), passthrough=(type(original),))

    assert type(raised.value) is type(original)
    assert raised.value is not original
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    _assert_value_free(_exception_text(raised.value))
    if isinstance(original, asyncio.IncompleteReadError):
        assert isinstance(raised.value, asyncio.IncompleteReadError)
        assert raised.value.expected == 64 and raised.value.partial == b""


class _Switch(LivePolicy):
    """A live policy the test turns on."""

    __slots__ = ("on",)

    def __init__(self) -> None:
        self.on = False

    def __bool__(self) -> bool:
        return self.on


@pytest.mark.parametrize("kind", ["coroutine", "task"])
@pytest.mark.parametrize("opted_in", [True, False], ids=["opted-in", "off"])
async def test_a_live_policy_is_read_when_the_call_fails(kind: str, opted_in: bool) -> None:
    policy = _Switch()

    async def fail() -> None:
        policy.on = opted_in
        raise _boom("live")

    awaitable = fail() if kind == "coroutine" else asyncio.ensure_future(fail())
    with pytest.raises(Exception) as raised:
        await redacted_call(policy, "live", awaitable)

    if opted_in:
        assert type(raised.value) is RedactedSSHConnectionError
        assert raised.value.__cause__ is None and raised.value.__context__ is None
        _assert_value_free(_exception_text(raised.value))
    else:
        assert type(raised.value) is RuntimeError
        assert SECRET in str(raised.value)


async def test_a_nested_live_policy_never_turns_an_enclosing_redaction_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    helper = logging.getLogger("agent-procutil")

    async def inner() -> None:
        try:
            raise _boom("helper")
        except RuntimeError:
            helper.warning("helper failed", exc_info=True)

    async def outer() -> None:
        await redacted_call(_Switch(), "inner", inner())

    await redacted_call(True, "outer", outer())

    assert [r for r in caplog.records if r.name == helper.name and r.exc_info]
    _assert_value_free(_rendered(caplog))
