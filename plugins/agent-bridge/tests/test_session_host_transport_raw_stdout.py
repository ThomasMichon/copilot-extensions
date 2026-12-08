"""CodeSpace and container transports forward ``raw_stdout`` only on request.

A stop verdict must reach the caller untrimmed so a trailing blank line reads
as unconfirmed; every other run keeps the manager's default call shape.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_bridge.session_host.codespace_transport import CodeSpaceTransport
from agent_bridge.session_host.container_transport import ContainerTransport
from ssh_manager import CodespaceConfigSource, ConnectionManager, SSHConfig


class _RecordingManager:
    def __init__(self) -> None:
        self.kwargs: list[dict[str, Any]] = []

    async def ensure_connected(self, name: str, source: object, forwards: object) -> None:
        return None

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0, **kwargs: Any,
    ) -> SimpleNamespace:
        self.kwargs.append({k: v for k, v in kwargs.items() if k != "input_bytes"})
        stdout = "full\n\n" if kwargs.get("raw_stdout") else "full"
        return SimpleNamespace(exit_code=0, stdout=stdout, stderr="")


class _Source:
    def get_ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="cs.example", user="vscode")


@pytest.mark.asyncio
async def test_codespace_transport_forwards_raw_stdout_only_when_asked() -> None:
    manager = _RecordingManager()
    transport = CodeSpaceTransport(
        "cs-example", "org/repo",
        manager=cast(ConnectionManager, manager),
        source=cast(CodespaceConfigSource, _Source()),
    )
    assert await transport.run("verdict", raw_stdout=True) == (0, "full\n\n", "")
    assert await transport.run("verdict") == (0, "full", "")
    assert manager.kwargs == [{"raw_stdout": True}, {}]


@pytest.mark.asyncio
async def test_container_transport_forwards_raw_stdout_only_when_asked() -> None:
    manager = _RecordingManager()
    transport = ContainerTransport(
        "example-1", {"host_alias": "agent-container-example-1"},
        state_command=["state"], manager=cast(ConnectionManager, manager),
    )
    assert await transport.run("verdict", raw_stdout=True) == (0, "full\n\n", "")
    assert await transport.run("verdict") == (0, "full", "")
    assert manager.kwargs == [{"raw_stdout": True}, {}]
