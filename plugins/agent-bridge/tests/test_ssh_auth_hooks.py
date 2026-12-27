"""SSH auth-hook planning moved out of ``transport`` without behaviour change."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge import transport
from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker
from agent_bridge.ssh_auth_hooks import RELAY_HOOK_NAME, plan_auth_hooks
from agent_bridge.transport import SpawnTarget, prepare_ssh_launch
from ssh_manager.confirmed_forwards import ForwardConfirmationError

_RELAY = {
    "name": RELAY_HOOK_NAME, "local_port": 7001, "remote_port": 7001,
    "env": {"LC_GIT_CREDENTIAL_RELAY": "7001"},
}
_OTHER = {"name": "other", "local_port": 7100, "env": {"OTHER_PORT": "7100"}}


def _plan(hooks: list[dict[str, Any]], alive: Any) -> tuple[Any, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    plan = plan_auth_hooks(
        hooks, tracker=ConnectTracker(lambda _e, d: events.append(d)), port_alive=alive,
    )
    return plan, events


def test_transport_reexports_the_relay_hook_name() -> None:
    assert transport.RELAY_HOOK_NAME == RELAY_HOOK_NAME == "git-credential-relay"


def test_live_hooks_forward_and_inject_env_in_order(caplog: pytest.LogCaptureFixture) -> None:
    later = {"name": "later", "env": {"OTHER_PORT": "override"}}
    with caplog.at_level(logging.INFO, logger="agent-bridge"):
        plan, events = _plan([_RELAY, _OTHER, later], lambda _p: True)

    assert plan.forwards == ["-R 7001:127.0.0.1:7001", "-R 7100:127.0.0.1:7100"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "OTHER_PORT": "override"}
    assert [(e["stage_name"], e["status"]) for e in events] == [
        (ConnectStage.TARGET_AUTH_ENV.name, "reached"),
    ]
    assert "Auth hook 'other': forwarding remote:7100 -> local:7100" in caplog.text
    assert "Auth hook 'later': injecting env vars: ['OTHER_PORT']" in caplog.text


def test_a_dead_hook_is_skipped_and_fails_the_stage_without_stopping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="agent-bridge"):
        plan, events = _plan([_RELAY, _OTHER], lambda p: p == 7001)

    assert plan.forwards == ["-R 7001:127.0.0.1:7001"]
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "7001", "OTHER_PORT": "7100"}
    assert [e["status"] for e in events] == ["failed"]
    assert events[-1]["retryable"] is False
    assert "port(s) not listening: [7100]" in events[-1]["detail"]
    assert "Auth hook 'other': local port 7100 is not listening" in caplog.text


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.query_ssh_policy",
        AsyncMock(return_value={
            "version": 1, "allowed": True, "repository": "/w",
            "expose_agent": None, "sources": [], "denied_by": [],
        }),
    )
    monkeypatch.setattr("agent_bridge.transport.get_live_relay_port", lambda: 7002)
    monkeypatch.setattr("agent_bridge.transport._check_port_alive", lambda _p: True)
    manager = MagicMock()
    manager.ensure_connected = AsyncMock()
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit", "expected"),
    [({}, "7002"), ({"LC_GIT_CREDENTIAL_RELAY": "9999"}, "9999")],
)
async def test_ssh_launch_merges_hook_env_beneath_the_target_env(
    connected: MagicMock, explicit: dict[str, str], expected: str,
) -> None:
    target = SpawnTarget(
        type="ssh", host="mesh-host", project="proj", cwd="/w", explicit_cwd=True,
        auth_hooks=[dict(_RELAY)], env=dict(explicit),
    )
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        manager, remote_cmd, forwards = await prepare_ssh_launch(target)

    assert manager is connected
    assert forwards == ["-R 127.0.0.1:7002:127.0.0.1:7002"]
    assert connected.ensure_connected.await_args.kwargs["port_forwards"] == forwards
    assert connected.ensure_connected.await_args.kwargs["confirm_session_remote_forwards"]
    assert target.env == {"LC_GIT_CREDENTIAL_RELAY": expected}
    assert f"export LC_GIT_CREDENTIAL_RELAY={expected}" in remote_cmd


@pytest.mark.asyncio
async def test_direct_ssh_keeps_legacy_forward_arguments(
    connected: MagicMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected.platform.supports_control_master = False
    connected.open_stdio_channel = AsyncMock()
    monkeypatch.setattr(transport, "get_default_manager", lambda: connected)
    target = SpawnTarget(type="ssh", host="mesh-host", project="proj", cwd="/w", explicit_cwd=True)
    await transport.spawn_ssh(target)
    assert connected.ensure_connected.await_args.kwargs == {"port_forwards": ["-R 7002:127.0.0.1:7002"]}
    assert not connected.open_stdio_channel.await_args.kwargs


@pytest.mark.asyncio
async def test_ssh_launch_starts_the_auth_stage_before_the_relay_lookup(
    connected: MagicMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[dict[str, Any]] = []
    at_lookup: list[list[tuple[str, str]]] = []

    def live_relay_port() -> int:
        at_lookup.append([(e["stage_name"], e["status"]) for e in events])
        return 7002

    monkeypatch.setattr("agent_bridge.transport.get_live_relay_port", live_relay_port)
    target = SpawnTarget(
        type="ssh", host="mesh-host", project="proj", cwd="/w", explicit_cwd=True,
        auth_hooks=[dict(_RELAY)],
    )
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        await prepare_ssh_launch(
            target, tracker=ConnectTracker(lambda _e, d: events.append(d)),
        )

    auth = ConnectStage.TARGET_AUTH_ENV.name
    assert at_lookup == [[(auth, "started")]]
    assert [(e["stage_name"], e["status"]) for e in events][:2] == [
        (auth, "started"), (auth, "reached"),
    ]


@pytest.mark.asyncio
async def test_unconfirmed_auth_hook_refuses_before_launch(
    connected: MagicMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected.ensure_connected.side_effect = ForwardConfirmationError(0)
    monkeypatch.setattr(transport, "get_default_manager", lambda: connected)
    target = SpawnTarget(
        type="ssh", host="mesh-host", project="proj", cwd="/w", explicit_cwd=True,
        auth_hooks=[dict(_RELAY)],
    )
    with pytest.raises(ConnectError) as refused:
        await transport.spawn_ssh(target, connect_timeout=30)
    assert refused.value.stage == ConnectStage.TARGET_AUTH_ENV
    assert not refused.value.retryable
    assert RELAY_HOOK_NAME in str(refused.value)
    assert "7002" not in str(refused.value)
    connected.ensure_connected.assert_awaited_once()
    connected.open_stdio_channel.assert_not_called()
