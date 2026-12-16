"""Strict-typed unit tests for CodeSpaceSpawner._poll_state timeout headroom."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from agent_bridge.session_host import spawner as sp


class _RecordingTransport:
    boundary = "codespace"

    def __init__(self, *, poll_result: tuple[int, str, str], tail_result: tuple[int, str, str] = (0, "", "")) -> None:
        self._poll_result = poll_result
        self._tail_result = tail_result
        self.calls: list[tuple[str, float]] = []

    async def push_file(self, local_path: str, remote_path: str) -> None:
        return None

    async def path_exists(self, remote_path: str) -> bool:
        return True

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        self.calls.append((command, timeout))
        if command.startswith("cat "):
            return self._poll_result
        if command.startswith("tail "):
            return self._tail_result
        return (0, "", "")

    def ssh_config(self) -> Any:
        return None


@pytest.mark.asyncio
async def test_poll_state_uses_direct_ssh_timeout_headroom() -> None:
    payload = json.dumps({
        "session_id": "sess1",
        "nonce": "n1",
        "pid": 111,
        "child_pid": 222,
        "port": 51000,
    })
    transport = _RecordingTransport(poll_result=(0, payload, ""))
    spawner_default = sp.CodeSpaceSpawner(transport, ready_timeout=90.0)
    await spawner_default._poll_state(
        "/home/vscode/.agent-bridge/session-hosts/host-sess1.json",
        "/tmp/host.log",
        session_id="sess1",
        nonce="n1",
    )
    assert len(transport.calls) == 1
    assert 30.0 <= transport.calls[0][1] <= 45.0

    transport_short = _RecordingTransport(poll_result=(0, payload, ""))
    spawner_short = sp.CodeSpaceSpawner(transport_short, ready_timeout=2.0)
    await spawner_short._poll_state(
        "/home/vscode/.agent-bridge/session-hosts/host-sess1.json",
        "/tmp/host.log",
        session_id="sess1",
        nonce="n1",
    )
    assert len(transport_short.calls) == 1
    assert 1.0 <= transport_short.calls[0][1] <= 2.0


@pytest.mark.asyncio
async def test_poll_state_timeout_reports_last_poll_failure_and_tail_headroom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([1000.0, 1000.0, 1000.0, 1100.0])
    monkeypatch.setattr(time, "time", lambda: next(clock, 1100.0))

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    transport = _RecordingTransport(poll_result=(-1, "", "direct ssh timed out"))
    spawner = sp.CodeSpaceSpawner(transport, ready_timeout=90.0)
    with pytest.raises(TimeoutError, match=r"last poll rc=-1 \(direct ssh timed out\)"):
        await spawner._poll_state(
            "/home/vscode/.agent-bridge/session-hosts/host-sess1.json",
            "/tmp/host.log",
            session_id="sess1",
            nonce="n1",
        )

    assert len(transport.calls) == 2
    assert transport.calls[0][0].startswith("cat ") and 30.0 <= transport.calls[0][1] <= 45.0
    assert transport.calls[1][0].startswith("tail ") and transport.calls[1][1] == 30.0
