"""Which transport failures prove a Session Host launch was never sent.

A launch whose SSH connection never opened sent nothing, so the spawner may
release its claim. Once the command is handed to SSH, a later failure (lost
output, reset) may follow a started Host and must not be marked unsent.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_bridge.session_host.codespace_transport import CodeSpaceTransport
from agent_bridge.session_host.container_transport import ContainerTransport
from agent_bridge.session_host.launch_stage import CommandNotSentError
from ssh_manager import ConnectionManager, SSHConfig


class _Source:
    def get_ssh_config(self) -> SSHConfig:
        return SSHConfig(host_alias="cs.example", user="vscode")


class _Manager:
    def __init__(self, *, connect: bool = True, output: bool = True) -> None:
        self._connect = connect
        self._output = output
        self.commands: list[str] = []

    async def ensure_connected(self, name: str, source: object, forwards: object) -> None:
        if not self._connect:
            raise OSError("connect refused")

    async def exec_command(self, name: str, command: str, **_: Any) -> SimpleNamespace:
        self.commands.append(command)
        if not self._output:
            raise ConnectionError("connection reset while reading output")
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


def _codespace(manager: _Manager) -> CodeSpaceTransport:
    return CodeSpaceTransport(
        "cs-example", "org/repo",
        manager=cast(ConnectionManager, manager), source=cast(Any, _Source()),
    )


def _container(manager: _Manager) -> ContainerTransport:
    return ContainerTransport(
        "example-1", {"host_alias": "agent-container-example-1-a1b2c3d4e5f6"},
        state_command=["state"], manager=cast(ConnectionManager, manager),
    )


_Build = Callable[[_Manager], "CodeSpaceTransport | ContainerTransport"]


@pytest.mark.asyncio
@pytest.mark.parametrize("build", [_codespace, _container], ids=["codespace", "container"])
async def test_only_a_failed_connect_proves_nothing_was_sent(build: _Build) -> None:
    """4837667869."""
    unsent = _Manager(connect=False)
    with pytest.raises(CommandNotSentError, match="connect refused") as refused:
        await build(unsent).run("echo hi")
    assert isinstance(refused.value, ConnectionError)
    assert unsent.commands == []

    sent = _Manager(output=False)
    with pytest.raises(ConnectionError) as lost:
        await build(sent).run("echo hi")
    assert not isinstance(lost.value, CommandNotSentError)
    assert sent.commands == ["echo hi"]
