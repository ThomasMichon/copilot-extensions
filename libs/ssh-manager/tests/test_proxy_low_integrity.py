"""Tests for opt-in Windows low_integrity spawn in proxy and relay_channel."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from ssh_manager import SSHConfig, proxy
from ssh_manager.relay_channel import SupervisedRelayForward


@pytest.mark.asyncio
async def test_create_ssh_subprocess_low_integrity_fails_closed_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(proxy, "_is_windows", lambda: False)
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    with pytest.raises(NotImplementedError, match="only supported on Windows"):
        await proxy.create_ssh_subprocess(
            "ssh", "host", config=SSHConfig("host"), low_integrity=True,
        )
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_ssh_subprocess_low_integrity_rejects_non_bool() -> None:
    with pytest.raises(ValueError, match="boolean"):
        await proxy.create_ssh_subprocess(
            "ssh", "host", config=SSHConfig("host"), low_integrity="yes",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_create_ssh_subprocess_default_omits_low_integrity_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[dict[str, Any]] = []
    fake_proc = Mock(pid=42, returncode=0, wait=AsyncMock(return_value=0))

    async def fake_spawn(*args: Any, **kwargs: Any) -> tuple[Any, None]:
        recorded.append(dict(kwargs))
        return fake_proc, None

    monkeypatch.setattr(proxy, "_is_windows", lambda: False)
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", fake_spawn)
    proc = await proxy.create_ssh_subprocess("ssh", "host", config=SSHConfig("host"))
    assert proc is fake_proc
    assert len(recorded) == 1
    assert "low_integrity" not in recorded[0]
    assert "require_job" not in recorded[0]


@pytest.mark.asyncio
async def test_windows_proxy_broker_propagates_low_integrity_and_require_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    child_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    brokers: list[proxy._ProxyBroker] = []

    fake_proc = Mock(pid=101, returncode=0, wait=AsyncMock(return_value=0))

    async def fake_spawn(*args: Any, **kwargs: Any) -> tuple[Any, None]:
        if args and args[0] == "ssh":
            root_calls.append((args, dict(kwargs)))
        else:
            child_calls.append((args, dict(kwargs)))
        return fake_proc, None

    class RecordingBroker(proxy._ProxyBroker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            brokers.append(self)

    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    monkeypatch.setattr(proxy, "_ProxyBroker", RecordingBroker)
    monkeypatch.setattr(
        proxy, "prepare_windows_launch",
        AsyncMock(side_effect=lambda args, cfg, *a, **k: (list(args), cfg)),
    )
    monkeypatch.setattr(proxy, "resolve_jump_route", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_resolve_shell", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_split_windows_command", lambda cmd: ["cloudflared", "access"])
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", fake_spawn)

    cfg = SSHConfig(host_alias="gateway", proxy_command="cloudflared access")
    proc = await proxy.create_ssh_subprocess("ssh", "gateway", config=cfg, low_integrity=True)
    assert proc is fake_proc
    assert len(root_calls) == 1
    assert root_calls[0][1]["low_integrity"] is True
    assert root_calls[0][1]["require_job"] is True
    assert len(brokers) == 1
    assert brokers[0]._low_integrity is True
    assert brokers[0]._require_job is True

    # Trigger _ProxyBroker._spawn_child directly to verify proxy child kwargs.
    child_proc, _ = await brokers[0]._spawn_child()
    assert child_proc is fake_proc
    assert len(child_calls) == 1
    assert child_calls[0][1]["low_integrity"] is True
    assert child_calls[0][1]["require_job"] is True
    await brokers[0].close()


@pytest.mark.asyncio
async def test_relay_channel_forwards_low_integrity_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeProc:
        pid = 555
        returncode: int | None = None
        stderr = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            self.returncode = 0
            return b"", b""

    async def fake_create(*args: Any, **kwargs: Any) -> FakeProc:
        calls.append(dict(kwargs))
        return FakeProc()

    monkeypatch.setattr("ssh_manager.relay_channel.create_ssh_subprocess", fake_create)
    monkeypatch.setattr("ssh_manager.relay_channel._READY_SETTLE_MAX", 0.01)

    with pytest.raises(ValueError, match="boolean"):
        SupervisedRelayForward(SSHConfig("host"), 9000, low_integrity="yes")  # type: ignore[arg-type]

    default_relay = SupervisedRelayForward(SSHConfig("host"), 9000, ready_timeout=0.05)
    await default_relay.establish()
    await default_relay.stop()
    assert "low_integrity" not in calls[-1]

    low_relay = SupervisedRelayForward(
        SSHConfig("host"), 9000, ready_timeout=0.05, low_integrity=True,
    )
    await low_relay.establish()
    await low_relay.stop()
    assert calls[-1]["low_integrity"] is True
