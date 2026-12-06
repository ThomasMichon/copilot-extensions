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

import ssh_manager.relay_channel as relay_mod
from ssh_manager import proxy
from ssh_manager.config_sources import SSHConfig
from ssh_manager.redaction import (
    RedactedSSHLaunchError,
    redacted_body,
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
    caplog: pytest.LogCaptureFixture,
) -> None:
    program = f"/missing/{SECRET}-proxy-profile-command"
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
    assert any("execute program '<redacted>'" in message for message in launches)
    assert SECRET not in _rendered(caplog)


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
        "execute program '<redacted>'",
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
