"""A prepared transport environment reaches the hosted child exactly.

ssh-manager's ``None`` means "inherit"; a mapping -- even an empty one -- is
the client's complete environment. The Host overlays the launch env on its
own (the bridge's) environment, so a complete environment must name every
ambient variable it drops for the Host to unset.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.hosted_transport_launch import launch_overlay, prepare_hosted_launch
from agent_bridge.transport import SpawnTarget
from agent_remote_driver.session_host.child_io import CHILD_ENV_UNSET_ENV, take_child_options

_SECRET = "HOSTED_ISOLATION_AMBIENT_SECRET"


def _host_child_env(overlay: Mapping[str, str]) -> dict[str, str]:
    """The environment the Host gives its child for ``overlay``."""
    child_env = os.environ.copy()
    child_env.update(overlay)
    take_child_options(child_env)
    return child_env


@pytest.fixture
def ssh_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(_SECRET, "bridge-credential")
    monkeypatch.setenv("VIRTUAL_ENV", "/bridge/venv")
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())

    def prepare(env: dict[str, str] | None) -> None:
        manager = MagicMock()
        manager.direct_stdio_command = AsyncMock(
            return_value=(["ssh", "-T", "--", "mesh-host", "copilot --acp"], env),
        )
        monkeypatch.setattr(
            "agent_bridge.transport.prepare_ssh_launch",
            AsyncMock(return_value=(manager, "copilot --acp", [])),
        )

    return prepare


@pytest.mark.asyncio
async def test_explicit_empty_ssh_environment_inherits_nothing(ssh_env: Any) -> None:
    ssh_env({})

    launch = await prepare_hosted_launch(SpawnTarget(type="ssh", host="mesh-host"))

    assert sorted(json.loads(launch.env[CHILD_ENV_UNSET_ENV])) == sorted(set(os.environ))
    assert _host_child_env(launch.env) == {}


@pytest.mark.asyncio
async def test_unpinned_ssh_environment_inherits_the_host_environment(ssh_env: Any) -> None:
    ssh_env(None)

    launch = await prepare_hosted_launch(SpawnTarget(type="ssh", host="mesh-host"))

    assert launch.env == {}
    child_env = _host_child_env(launch.env)
    assert child_env[_SECRET] == "bridge-credential" and child_env["VIRTUAL_ENV"] == "/bridge/venv"


@pytest.mark.asyncio
async def test_explicit_empty_command_environment_inherits_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_SECRET, "bridge-credential")
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch",
        AsyncMock(return_value=(["provider", "exec"], {})),
    )

    launch = await prepare_hosted_launch(SpawnTarget(type="command", spawn_command=["provider", "exec"]))

    assert _host_child_env(launch.env) == {}


def test_overlay_keeps_supplied_values_and_unsets_only_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_SECRET, "bridge-credential")
    monkeypatch.setenv("HOSTED_ISOLATION_KEPT", "ambient")

    overlay = launch_overlay({"HOSTED_ISOLATION_KEPT": "pinned"})

    assert _host_child_env(overlay) == {"HOSTED_ISOLATION_KEPT": "pinned"}
    assert launch_overlay(None) == {}
