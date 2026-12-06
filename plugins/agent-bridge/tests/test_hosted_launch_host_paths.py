"""Paths a hosted launch hands its Session Host, and the work to make them.

The Host starts in its own working directory, so a path relative to the
frontend's directory (a relative ``AGENT_BRIDGE_CONFIG_DIR``, a relative
launch cwd) would name a different file there. Creating those directories and
pruning old logs is filesystem work, kept off the bridge's event loop.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from agent_remote_driver.session_host.child_io import CHILD_STDERR_LOG_ENV

from agent_bridge.hosted_transport_launch import (
    HostedLaunchCustody, _new_stderr_log, prepare_hosted_launch,
)
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_bridge.session_host.spawner import SpawnedHost
from agent_bridge.transport import SpawnTarget


def test_stderr_log_under_a_relative_config_dir_is_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", "state")

    log_path = _new_stderr_log("sid-relative")

    assert os.path.isabs(log_path)
    assert os.path.samefile(os.path.dirname(log_path), tmp_path / "state" / "hosted-stderr")


@pytest.mark.asyncio
async def test_custody_hands_the_host_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", "state")
    (tmp_path / "work").mkdir()
    sent: dict[str, Any] = {}

    async def spawn(self: Any, child_argv: list[str], **kwargs: Any) -> SpawnedHost:
        sent.update(kwargs)
        return SpawnedHost(local_port=0, host_pid=0, child_pid=0, protocol_version=1)

    monkeypatch.setattr(LocalSpawner, "spawn", spawn)
    custody = HostedLaunchCustody()
    custody.capture_stderr = True

    await custody.spawn(["agent"], cwd="work", env={}, session_id="sid-relative")

    log_path = sent["env"][CHILD_STDERR_LOG_ENV]
    assert os.path.isabs(log_path) and log_path == custody.stderr_log
    assert os.path.samefile(os.path.dirname(log_path), tmp_path / "state" / "hosted-stderr")
    assert os.path.isabs(sent["cwd"]) and os.path.samefile(sent["cwd"], tmp_path / "work")


@pytest.mark.asyncio
async def test_launch_filesystem_work_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.hosted_transport_launch as hosted

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "state"))
    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}

    def recorded(name: str, real: Any) -> Any:
        def call(*args: Any) -> Any:
            threads[name] = threading.get_ident()
            return real(*args)

        return call

    monkeypatch.setattr(hosted, "_host_cwd", recorded("host_cwd", hosted._host_cwd))
    monkeypatch.setattr(hosted, "_new_stderr_log", recorded("stderr_log", hosted._new_stderr_log))
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr(
        "agent_bridge.transport.prepare_command_launch",
        AsyncMock(return_value=(["provider", "exec"], {})),
    )

    async def spawn(self: Any, child_argv: list[str], **kwargs: Any) -> SpawnedHost:
        return SpawnedHost(local_port=0, host_pid=0, child_pid=0, protocol_version=1)

    monkeypatch.setattr(LocalSpawner, "spawn", spawn)

    launch = await prepare_hosted_launch(
        SpawnTarget(type="command", spawn_command=["provider", "exec"]),
    )
    custody = HostedLaunchCustody()
    custody.capture_stderr = True
    await custody.spawn(launch.argv, cwd=launch.cwd, env=launch.env, session_id="sid-off-loop")

    assert set(threads) == {"host_cwd", "stderr_log"}
    assert loop_thread not in threads.values()
    assert os.path.isdir(tmp_path / "state" / "hosted-stderr")
