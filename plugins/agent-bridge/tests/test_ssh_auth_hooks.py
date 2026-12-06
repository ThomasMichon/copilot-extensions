"""Hosted SSH sessions own their auth-hook forwards on ports of their own.

The bridge's SSH connection (ControlMaster) holds each hook's declared
``-R`` listener. A Session-Host-hosted SSH client outlives that connection,
so it forwards on a session port nobody else holds and the remote command's
hook environment names that port; the connection keeps the declared one.
"""

from __future__ import annotations

import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker
from agent_bridge.ssh_auth_hooks import SESSION_PORT_RANGE, plan_auth_hooks
from agent_bridge.transport import SpawnTarget, prepare_ssh_launch

_RELAY = {
    "name": "git-credential-relay", "local_port": 7001, "remote_port": 7001,
    "env": {"LC_GIT_CREDENTIAL_RELAY": "7001"},
}


def _tracker() -> tuple[ConnectTracker, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    return ConnectTracker(lambda _e, d: events.append(d)), events


def _plan(hooks: list[dict[str, Any]], **kwargs: Any) -> Any:
    tracker, _ = _tracker()
    return plan_auth_hooks(
        hooks, host="mesh-host", tracker=tracker, port_alive=lambda _p: True, **kwargs,
    )


def _owned_port(forward: str) -> int:
    flag, spec = forward.split(" ", 1)
    assert flag == "-R"
    return int(spec.split(":", 1)[0])


def test_connection_wiring_is_unchanged_without_owned_forwards() -> None:
    plan = _plan([_RELAY])

    assert plan.forwards == ["-R 7001:127.0.0.1:7001"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001"}
    assert plan.owned_forwards == [] and plan.owned_env == {}


def test_owned_forward_uses_a_session_port_and_rewrites_the_advertised_env() -> None:
    plan = _plan([_RELAY], own_forwards=True)

    assert plan.forwards == ["-R 7001:127.0.0.1:7001"]
    [forward] = plan.owned_forwards
    port = _owned_port(forward)
    assert forward == f"-R {port}:127.0.0.1:7001"
    assert port != 7001 and port in SESSION_PORT_RANGE
    assert plan.owned_env == {"LC_GIT_CREDENTIAL_RELAY": str(port)}


def test_owned_ports_skip_declared_and_already_chosen_ports() -> None:
    other = {
        "name": "other", "local_port": 7100, "remote_port": 22000,
        "env": {"OTHER_PORT": "22000", "OTHER_MODE": "tcp"},
    }
    rng = MagicMock(spec=random.Random)
    # A declared remote port, then a repeat, must both be skipped.
    rng.choice.side_effect = [22000, 21000, 21000, 23000]

    plan = _plan([_RELAY, other], own_forwards=True, rng=rng)

    assert plan.owned_forwards == ["-R 21000:127.0.0.1:7001", "-R 23000:127.0.0.1:7100"]
    assert plan.owned_env == {"LC_GIT_CREDENTIAL_RELAY": "21000", "OTHER_PORT": "23000"}


def test_two_launches_get_distinct_session_ports() -> None:
    rng = random.Random(1)
    seen = {_owned_port(_plan([_RELAY], own_forwards=True, rng=rng).owned_forwards[0])
            for _ in range(2)}
    assert len(seen) == 2


def test_hook_that_does_not_advertise_its_port_is_refused() -> None:
    tracker, events = _tracker()
    opaque = {"name": "opaque", "local_port": 7200, "env": {"OPAQUE_URL": "http://localhost"}}

    with pytest.raises(ConnectError) as ei:
        plan_auth_hooks(
            [opaque], host="mesh-host", tracker=tracker, port_alive=lambda _p: True,
            own_forwards=True,
        )

    assert ei.value.stage is ConnectStage.TARGET_AUTH_ENV and ei.value.retryable is False
    assert "opaque" in str(ei.value)
    assert [d["status"] for d in events if d["stage_name"] == "TARGET_AUTH_ENV"] == [
        "started", "failed",
    ]


def test_dead_hook_is_skipped_rather_than_owned() -> None:
    tracker, events = _tracker()

    plan = plan_auth_hooks(
        [_RELAY], host="mesh-host", tracker=tracker, port_alive=lambda _p: False,
        own_forwards=True,
    )

    assert plan.forwards == plan.owned_forwards == [] and plan.owned_env == {}
    failed = [d for d in events if d["status"] == "failed"]
    assert failed and failed[0]["retryable"] is False


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.query_ssh_policy",
        AsyncMock(return_value={
            "version": 1, "allowed": True, "repository": "/w",
            "expose_agent": None, "sources": [], "denied_by": [],
        }),
    )
    monkeypatch.setattr("agent_bridge.transport.get_live_relay_port", lambda: 7001)
    monkeypatch.setattr("agent_bridge.transport._check_port_alive", lambda _p: True)
    manager = MagicMock()
    manager.ensure_connected = AsyncMock()
    return manager


def _target() -> SpawnTarget:
    # The persisted env carries the declared port from an earlier launch.
    return SpawnTarget(
        type="ssh", host="mesh-host", project="proj", cwd="/w", explicit_cwd=True,
        auth_hooks=[dict(_RELAY)], env={"LC_GIT_CREDENTIAL_RELAY": "7001"},
    )


@pytest.mark.asyncio
async def test_hosted_launch_owns_its_forward_and_the_connection_keeps_the_declared_one(
    connected: MagicMock,
) -> None:
    target = _target()
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        _, remote_cmd, forwards = await prepare_ssh_launch(target, own_forwards=True)

    assert connected.ensure_connected.await_args.kwargs["port_forwards"] == [
        "-R 7001:127.0.0.1:7001",
    ]
    [forward] = forwards
    port = _owned_port(forward)
    assert port != 7001
    assert f"export LC_GIT_CREDENTIAL_RELAY={port}" in remote_cmd
    assert "LC_GIT_CREDENTIAL_RELAY=7001" not in remote_cmd
    # The session port is not persisted onto the target.
    assert target.env["LC_GIT_CREDENTIAL_RELAY"] == "7001"


@pytest.mark.asyncio
async def test_connection_launch_still_returns_the_declared_forwards(connected: MagicMock) -> None:
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        _, remote_cmd, forwards = await prepare_ssh_launch(_target())

    assert forwards == ["-R 7001:127.0.0.1:7001"]
    assert "export LC_GIT_CREDENTIAL_RELAY=7001" in remote_cmd
