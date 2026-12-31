"""The launch's unset list follows the Host's environment-name rule.

The Host unsets names case-insensitively on Windows, so a launch that lists
the ambient ``PATH`` while supplying ``Path`` would lose the supplied value.
Preparation and the custody's final filter share the Host's rule.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.hosted_transport_launch import HostedLaunchCustody, launch_overlay, unset_names
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_bridge.session_host.spawner import SpawnedHost
from agent_remote_driver.session_host import child_io
from agent_remote_driver.session_host.child_io import CHILD_ENV_UNSET_ENV, take_child_options


@pytest.fixture
def windows_names(monkeypatch: pytest.MonkeyPatch) -> None:
    # Switch only the environment-name rule; the rest of the process stays native.
    monkeypatch.setattr(child_io, "sys", SimpleNamespace(platform="win32"))


def test_windows_overlay_keeps_a_differently_cased_supplied_name(
    windows_names: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "C:\\bridge")
    monkeypatch.setenv("HOSTED_CASEFOLD_AMBIENT", "x")

    overlay = launch_overlay({"Path": "C:\\tools"})

    listed = json.loads(overlay[CHILD_ENV_UNSET_ENV])
    assert "PATH" not in listed and "HOSTED_CASEFOLD_AMBIENT" in listed
    child_env = os.environ.copy()
    child_env.update(overlay)
    take_child_options(child_env)
    assert child_env["Path"] == "C:\\tools" and "HOSTED_CASEFOLD_AMBIENT" not in child_env


def test_posix_names_stay_case_sensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(child_io, "sys", SimpleNamespace(platform="linux"))

    assert unset_names(["PATH", "HOME"], ["Path"]) == ["HOME", "PATH"]


@pytest.mark.asyncio
async def test_custody_filter_drops_names_the_final_overlay_supplies_in_any_case(
    windows_names: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def spawn(self: Any, child_argv: list[str], **kwargs: Any) -> SpawnedHost:
        seen.update(kwargs["env"])
        return SpawnedHost(local_port=0, host_pid=0, child_pid=0, protocol_version=1)

    monkeypatch.setattr(LocalSpawner, "spawn", spawn)
    env = {
        "Agent_Bridge_Session_Id": "sid-case",
        "Path": "C:\\tools",
        CHILD_ENV_UNSET_ENV: json.dumps(["AGENT_BRIDGE_SESSION_ID", "HOME", "PATH"]),
    }

    await HostedLaunchCustody().spawn(["ssh"], env=env, session_id="sid-case")

    assert json.loads(seen[CHILD_ENV_UNSET_ENV]) == ["HOME"]
