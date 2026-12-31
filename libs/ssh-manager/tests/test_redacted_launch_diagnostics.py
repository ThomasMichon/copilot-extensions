"""A launch under ``redact_diagnostics`` stays value-free below ssh-manager.

Three paths sit under ssh-manager's own exits: agent-procutil's Windows Job
helpers, which log their failures with a traceback; asyncio's debug-mode
launch records, which name the program being started; and background tasks
cancelled before their first step. None of them may carry a secret-bearing
value or leave an unawaited coroutine behind when the policy is on.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import traceback
import warnings
from typing import Any

import agent_procutil
import pytest

import ssh_manager.process as process_mod
import ssh_manager.relay_channel as relay_mod
from ssh_manager import proxy
from ssh_manager.config_sources import SSHConfig
from ssh_manager.forward import LocalForward
from ssh_manager.redaction import (
    RedactedSSHConnectionError,
    RedactedSSHLaunchError,
    redacted_body,
    redacted_exit,
    withheld_launch_program,
)
from ssh_manager.relay_channel import SupervisedRelayForward

SECRET = "sk-SECRETlaunch0123456789"
HOST = "secret-launch-host.example"


class _SuspendedProc:
    pid = 4343
    returncode: int | None = None

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int | None:
        return self.returncode


def _config() -> SSHConfig:
    return SSHConfig(host_alias=HOST)


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    return "\n".join(parts)


@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
async def test_job_helper_failures_never_chain_a_callers_handled_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redact: bool,
) -> None:
    # The real Job assignment and resume helpers run, and fail, as they would
    # on a host where the Win32 calls fail: only process creation is faked.
    async def suspended(*_args: Any, **_kwargs: Any) -> _SuspendedProc:
        return _SuspendedProc()

    monkeypatch.setattr(agent_procutil, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_procutil, "_kernel32", _unavailable)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", suspended)
    caplog.set_level(logging.DEBUG)

    try:
        raise RuntimeError(f"caller is handling {SECRET}")
    except RuntimeError:
        with pytest.raises(Exception) as raised:
            await proxy.create_ssh_subprocess(
                "ssh", "-N", HOST, config=_config(),
                **({"redact_diagnostics": True} if redact else {}),
            )

    helper_records = [
        r for r in caplog.records if r.name == agent_procutil.log.name and r.exc_info
    ]
    assert helper_records, "the Job helpers did not log their failures"
    if redact:
        assert isinstance(raised.value, RedactedSSHLaunchError)
        assert SECRET not in _rendered(caplog)
    else:
        assert SECRET in _rendered(caplog)


def _unavailable() -> Any:
    raise OSError("kernel32 is unavailable")


async def test_redacted_launch_withholds_the_program_from_asyncio_debug_records(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    program = f"/missing/{SECRET}-proxy-profile-command"
    # Only asyncio's launch record is under test: the direct-launch branch
    # skips Windows profile preparation, which would run the program first.
    monkeypatch.setattr(proxy, "_is_windows", lambda: False)
    loop = asyncio.get_running_loop()
    caplog.set_level(logging.DEBUG)
    loop.set_debug(True)
    try:
        with pytest.raises(RedactedSSHLaunchError):
            await proxy.create_ssh_subprocess(
                program, "-N", HOST, config=_config(), redact_diagnostics=True,
            )
    finally:
        loop.set_debug(False)

    launches = [r.getMessage() for r in caplog.records if r.name == "asyncio"]
    assert any("execute program <redacted>" in message for message in launches)
    assert SECRET not in _rendered(caplog)


async def test_a_launch_finishing_as_its_caller_is_cancelled_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The launch runs in its caller's task, so a cancellation requested as it
    # finishes is delivered at the caller's next suspension, once the caller
    # already holds the process.
    launched = _SuspendedProc()
    received: list[Any] = []
    owner: asyncio.Future[Any] | None = None

    async def launch(*_args: Any, **_kwargs: Any) -> _SuspendedProc:
        assert owner is not None
        owner.cancel()
        return launched

    monkeypatch.setattr(proxy, "_launch_ssh", launch)

    async def own() -> None:
        received.append(await proxy.create_ssh_subprocess(
            "ssh", "-N", HOST, config=_config(), redact_diagnostics=True,
        ))
        await asyncio.sleep(0)

    owner = asyncio.ensure_future(own())
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert received == [launched]


def test_withheld_program_rewrites_only_records_naming_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    asyncio_log = logging.getLogger("asyncio")
    caplog.set_level(logging.DEBUG, logger="asyncio")
    secret_program = f"/opt/{SECRET}/proxy"

    with withheld_launch_program(True, secret_program):
        asyncio_log.debug("execute program %r", secret_program)
        asyncio_log.debug("execute program %r", "/usr/bin/unrelated")
    with withheld_launch_program(False, secret_program):
        asyncio_log.debug("default policy %s", secret_program)
    asyncio_log.debug("after the launch %s", secret_program)

    assert [r.getMessage() for r in caplog.records] == [
        "execute program <redacted>",
        "execute program '/usr/bin/unrelated'",
        f"default policy {secret_program}",
        f"after the launch {secret_program}",
    ]


async def test_task_cancelled_before_its_first_step_creates_no_inner_coroutine() -> None:
    started: list[bool] = []

    async def body() -> None:
        started.append(True)

    def factory() -> Any:
        return body()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        task = asyncio.ensure_future(redacted_body(True, "cancelled body", factory))
        task.cancel()
        await asyncio.wait({task})
        del task
        gc.collect()

    assert started == []
    assert not [w for w in caught if "never awaited" in str(w.message)]


async def test_a_body_factory_failing_synchronously_leaves_its_task_value_free() -> None:
    def factory() -> Any:
        raise RuntimeError(f"factory failed: {SECRET}")

    task = asyncio.ensure_future(redacted_body(True, "factory body", factory))
    await asyncio.wait({task})

    error = task.exception()
    assert isinstance(error, RedactedSSHConnectionError)
    assert error.__cause__ is None and error.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(error))


class _Called:
    _redact = True

    @redacted_exit("called method")
    async def run(self) -> None:
        return None


async def test_a_redacted_exit_failing_as_it_is_called_leaves_value_free() -> None:
    # Binding the call fails before any body runs, naming the offending keyword.
    with pytest.raises(RedactedSSHConnectionError) as raised:
        await _Called().run(**{SECRET: True})

    error = raised.value
    assert error.__cause__ is None and error.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(error))


async def test_redacted_relay_immediate_start_stop_leaves_no_unawaited_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def established(_self: Any) -> None:
        return None

    async def monitor(_self: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "establish", established)
    monkeypatch.setattr(SupervisedRelayForward, "_monitor", monitor)
    relay = SupervisedRelayForward(_config(), 41000, redact_diagnostics=True)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await relay.start()
        await relay.stop()
        for _ in range(3):
            await asyncio.sleep(0)
            gc.collect()

    assert not [w for w in caught if "never awaited" in str(w.message)]


@pytest.mark.parametrize("held", [
    ("ssh", f"/private/ssh-{SECRET}"),
    ("x/s", f"/ssh-{SECRET}"),
], ids=["contained", "overlapping"])
def test_withheld_programs_that_overlap_leave_no_remainder(
    caplog: pytest.LogCaptureFixture, held: tuple[str, str],
) -> None:
    asyncio_log = logging.getLogger("asyncio")
    caplog.set_level(logging.DEBUG, logger="asyncio")

    with withheld_launch_program(True, held[0]), withheld_launch_program(True, held[1]):
        asyncio_log.debug("execute program %r", held[1])
        asyncio_log.debug("execute program %s", "x" + held[1])

    rendered = "\n".join(r.getMessage() for r in caplog.records)
    assert SECRET not in rendered
    assert caplog.records[0].getMessage() == "execute program <redacted>"


class _Exits:
    def __init__(self, redact: bool) -> None:
        self._redact = redact
        self.settled = False

    @redacted_exit("redacted method")
    async def acquires(self, owner: asyncio.Future[Any]) -> str:
        # Cancellation of the caller is requested as the body succeeds.
        owner.cancel()
        return "resource"

    @redacted_exit("redacted method")
    async def fails_from_a_future(self) -> None:
        # The failure reaches this method by being thrown into it from a
        # pending future, the path that chains handled exceptions.
        failing: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(failing.set_exception, RuntimeError(SECRET))
        await failing

    @redacted_exit("redacted method")
    async def settles_slowly(self, started: asyncio.Event) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            self.settled = True


@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
async def test_a_redacted_exit_finishing_as_its_caller_is_cancelled_hands_over_its_result(
    redact: bool,
) -> None:
    # A resource-acquiring exit (a forward or relay establish) runs in its
    # caller's task: its result reaches the caller before the cancellation.
    received: list[str] = []
    owner: asyncio.Future[None] | None = None

    async def own() -> None:
        assert owner is not None
        received.append(await _Exits(redact).acquires(owner))
        await asyncio.sleep(0)

    owner = asyncio.ensure_future(own())
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert received == ["resource"]


class _ExitingProc:
    pid = None
    returncode: int | None = None

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int | None:
        return self.returncode


@pytest.mark.parametrize("redact", [True, False], ids=["redacted", "default"])
async def test_forward_cancel_job_close_failure_never_chains_a_callers_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redact: bool,
) -> None:
    # The real JobHandle.close() runs and logs its failure with a traceback.
    monkeypatch.setattr(agent_procutil, "_kernel32", _unavailable)
    proc = _ExitingProc()
    monkeypatch.setitem(process_mod._OWNER_JOBS, id(proc), agent_procutil.JobHandle(object()))
    forward = LocalForward(_config(), 4100, local_port=45123, redact_diagnostics=redact)
    forward._proc = proc  # type: ignore[assignment]
    caplog.set_level(logging.DEBUG)

    try:
        raise RuntimeError(f"caller is handling {SECRET}")
    except RuntimeError:
        await forward.cancel()

    assert proc.returncode == -9
    assert [r for r in caplog.records if r.name == agent_procutil.log.name and r.exc_info]
    assert (SECRET in _rendered(caplog)) is not redact



async def test_redacted_exit_after_a_thrown_failure_keeps_the_callers_exception_out() -> None:
    try:
        raise RuntimeError(f"caller is handling {SECRET}")
    except RuntimeError:
        with pytest.raises(Exception) as raised:
            await _Exits(True).fails_from_a_future()

    error = raised.value
    assert error.__cause__ is None and error.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(error))


async def test_cancelling_a_redacted_exit_waits_for_its_body_to_settle() -> None:
    exits = _Exits(True)
    started = asyncio.Event()
    caller = asyncio.ensure_future(exits.settles_slowly(started))
    await started.wait()

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert exits.settled


class _ShutdownCleanup:
    def __init__(self, started: asyncio.Event) -> None:
        self._redact = True
        self._started = started

    @redacted_exit("shutdown cleanup")
    async def run(self) -> None:
        self._started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError(f"cleanup failed: {SECRET}") from None


def test_runner_shutdown_never_reports_a_waiting_callers_exception() -> None:
    # The cleanup body runs in the waiter's task, inside its secret-bearing
    # handler. The runner cancels the waiter, the body fails, and the runner
    # then reports the waiter task's stored exception.
    reports: list[dict[str, Any]] = []
    waiters: list[asyncio.Task[None]] = []

    async def waiter(cleanup: _ShutdownCleanup) -> None:
        try:
            raise RuntimeError(f"caller is handling {SECRET}")
        except RuntimeError:
            await cleanup.run()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: reports.append(context))
        started = asyncio.Event()
        waiters.append(loop.create_task(waiter(_ShutdownCleanup(started))))
        await started.wait()

    asyncio.run(main())

    reported = [context["exception"] for context in reports if context.get("exception")]
    assert reported, "the runner reports the waiter's failure"
    links: list[BaseException] = []
    for exc in reported:
        link: BaseException | None = exc
        while link is not None and link not in links:
            links.append(link)
            link = link.__cause__ or link.__context__
    text = "\n".join([*(repr(link) for link in links), *(
        "".join(traceback.format_exception(exc)) for exc in reported
    )])
    assert SECRET not in text
