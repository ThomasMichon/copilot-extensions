"""``redact_diagnostics`` keeps forward/relay logs and errors value-free.

A boundary whose far side or ssh configuration must stay out of logs opts in;
every log record (any level, including formatted tracebacks) and every raised
error then carries only the stage, counts, ports and exception type names.
The default keeps the full diagnostics other consumers rely on.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from typing import Any

import pytest

import ssh_manager.forward as forward_mod
import ssh_manager.relay_channel as relay_mod
from ssh_manager.config_sources import SSHConfig
from ssh_manager.forward import LocalForward
from ssh_manager.relay_channel import SupervisedRelayForward, _SettleResult

SECRET = "sk-SECRETtoken0123456789"
HOST = "secret-mesh-host.example"
REMOTE = "secret-remote-loopback"


class _Proc:
    def __init__(self, returncode: int | None = 255, stderr: bytes = b"") -> None:
        self.pid = 4242
        self.returncode = returncode
        self.stderr: asyncio.StreamReader | None = None
        if stderr:
            reader = asyncio.StreamReader()
            reader.feed_data(stderr)
            reader.feed_eof()
            self.stderr = reader


def _config() -> SSHConfig:
    return SSHConfig(host_alias=HOST, user=f"user-{SECRET}")


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    return "\n".join(parts)


def _exception_text(exc: BaseException) -> str:
    return "\n".join([
        str(exc), repr(exc), repr(exc.__cause__), repr(exc.__context__),
        "".join(traceback.format_exception(exc)),
    ])


def _assert_value_free(text: str) -> None:
    for value in (SECRET, HOST, REMOTE):
        assert value not in text


def _patch_relay(monkeypatch: pytest.MonkeyPatch, stderr: str) -> None:
    async def spawn(*_args: Any, **_kwargs: Any) -> _Proc:
        return _Proc(returncode=255)

    async def settled(_self: SupervisedRelayForward, _proc: Any) -> _SettleResult:
        return _SettleResult(False, stderr, True)

    async def terminate(_self: SupervisedRelayForward, _proc: Any) -> None:
        return None

    async def sleep(_self: SupervisedRelayForward, _delay: float) -> None:
        return None

    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", settled)
    monkeypatch.setattr(SupervisedRelayForward, "_terminate", terminate)
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", sleep)


async def test_redacted_relay_failure_keeps_stderr_and_target_out_of_logs_and_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _patch_relay(monkeypatch, f"Warning: remote port forwarding failed {SECRET}")
    relay = SupervisedRelayForward(_config(), 41000, redact_diagnostics=True)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ConnectionError) as raised:
        await relay.establish()

    _assert_value_free(_exception_text(raised.value))
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    rendered = _rendered(caplog)
    _assert_value_free(rendered)
    assert "remote port forwarding failed" in rendered  # the stage survives


async def test_default_relay_failure_keeps_its_stderr_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _patch_relay(monkeypatch, f"Warning: remote port forwarding failed {SECRET}")
    relay = SupervisedRelayForward(_config(), 41000)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ConnectionError) as raised:
        await relay.establish()

    assert SECRET in str(raised.value) and HOST in str(raised.value)
    assert SECRET in _rendered(caplog)


@pytest.mark.parametrize(
    ("redact", "leaks"), [(True, False), (False, True)],
)
async def test_relay_monitor_failures_log_only_type_names_when_redacted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    redact: bool, leaks: bool,
) -> None:
    calls: list[int] = []

    async def establish(_self: SupervisedRelayForward) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError(f"far side said {SECRET}")

    async def cancel(_self: SupervisedRelayForward) -> None:
        return None

    async def sleep(_self: SupervisedRelayForward, _delay: float) -> None:
        return None

    async def probe() -> bool:
        raise RuntimeError(f"probe said {SECRET}")

    def on_pid_change() -> None:
        raise RuntimeError(f"callback said {SECRET}")

    monkeypatch.setattr(SupervisedRelayForward, "establish", establish)
    monkeypatch.setattr(SupervisedRelayForward, "_cancel_process", cancel)
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", sleep)
    relay = SupervisedRelayForward(
        _config(), 41000, serving_probe=probe, on_pid_change=on_pid_change,
        redact_diagnostics=redact,
    )
    relay._proc = _Proc(returncode=None)  # type: ignore[assignment]
    caplog.set_level(logging.DEBUG)

    assert await relay._restart_reason() == "serving probe raised"
    assert await relay._restart_with_backoff("serving probe raised") is True
    relay._notify_pid_change()

    rendered = _rendered(caplog)
    assert (SECRET in rendered) is leaks
    if redact:
        _assert_value_free(rendered)
        for name in ("RuntimeError", "ConnectionError"):
            assert name in rendered


def _patch_forward(monkeypatch: pytest.MonkeyPatch, *, ready: bool) -> None:
    async def spawn(*_args: Any, **_kwargs: Any) -> _Proc:
        return _Proc(returncode=None if ready else 255, stderr=SECRET.encode())

    async def wait_ready(_self: LocalForward, _proc: Any, _port: int) -> bool:
        return ready

    async def kill(_proc: Any) -> None:
        return None

    monkeypatch.setattr(forward_mod, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(LocalForward, "_wait_ready", wait_ready)
    monkeypatch.setattr(LocalForward, "_kill", staticmethod(kill))


@pytest.mark.parametrize("ready", [True, False])
async def test_redacted_local_forward_keeps_target_host_and_stderr_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ready: bool,
) -> None:
    _patch_forward(monkeypatch, ready=ready)
    forward = LocalForward(
        _config(), 4100, local_port=45123, remote_host=REMOTE, redact_diagnostics=True,
    )
    caplog.set_level(logging.DEBUG)

    if ready:
        assert await forward.establish() == 45123
    else:
        with pytest.raises(ConnectionError) as raised:
            await forward.establish()
        _assert_value_free(_exception_text(raised.value))
        assert "4100" in str(raised.value)
    _assert_value_free(_rendered(caplog))


async def test_default_local_forward_failure_keeps_its_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_forward(monkeypatch, ready=False)
    forward = LocalForward(_config(), 4100, local_port=45123, remote_host=REMOTE)

    with pytest.raises(ConnectionError) as raised:
        await forward.establish()

    assert SECRET in str(raised.value) and REMOTE in str(raised.value)
