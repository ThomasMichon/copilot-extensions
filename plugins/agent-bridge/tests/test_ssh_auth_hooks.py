"""Hosted SSH sessions own their auth-hook forwards on ports of their own.

The bridge's SSH connection (ControlMaster) holds each hook's declared
``-R`` listener. A Session-Host-hosted SSH client outlives that connection,
so it forwards on a session port nobody else holds and the remote command's
hook environment names that port; the connection keeps the declared one.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.connect import ConnectError, ConnectStage, ConnectTracker
from agent_bridge.ssh_auth_hooks import (
    SESSION_PORT_RANGE,
    AuthHookPlan,
    bind_owned_forwards,
    failed_forward_ports,
    plan_auth_hooks,
    serve_port_alias,
)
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
    kwargs.setdefault("port_alive", lambda _p: True)
    return plan_auth_hooks(hooks, host="mesh-host", tracker=tracker, **kwargs)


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


_OTHER = {
    "name": "other", "local_port": 7100, "remote_port": 20001,
    "env": {"OTHER_PORT": "20001", "OTHER_MODE": "tcp"},
}


def _refusal(hooks: list[dict[str, Any]], **kwargs: Any) -> tuple[ConnectError, list[str]]:
    tracker, events = _tracker()
    kwargs.setdefault("port_alive", lambda _p: True)
    with pytest.raises(ConnectError) as ei:
        plan_auth_hooks(hooks, host="mesh-host", tracker=tracker, own_forwards=True, **kwargs)
    assert ei.value.stage is ConnectStage.TARGET_AUTH_ENV and ei.value.retryable is False
    return ei.value, [d["status"] for d in events if d["stage_name"] == "TARGET_AUTH_ENV"]


def test_owned_ports_are_distinct_and_avoid_every_reserved_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pool of four: two declared ports and one excluded leave exactly 20003.
    monkeypatch.setattr("agent_bridge.ssh_auth_hooks.SESSION_PORT_RANGE", range(20000, 20004))
    relay = {**_RELAY, "local_port": 20000, "remote_port": 20000,
             "env": {"LC_GIT_CREDENTIAL_RELAY": "20000"}}

    plan = _plan([relay], own_forwards=True, exclude_ports=[20001, 20002],
                 rng=random.Random(0))
    assert [f.port for f in plan.owned] == [20003]

    plan = _plan([relay, _OTHER], own_forwards=True, rng=random.Random(0))
    ports = [f.port for f in plan.owned]
    assert sorted(ports) == [20002, 20003]
    assert plan.owned_env == {"LC_GIT_CREDENTIAL_RELAY": str(ports[0]),
                              "OTHER_PORT": str(ports[1])}


def test_exhausted_session_ports_are_refused_without_spinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.ssh_auth_hooks.SESSION_PORT_RANGE", range(20000, 20002))
    relay = {**_RELAY, "local_port": 20000, "remote_port": 20000,
             "env": {"LC_GIT_CREDENTIAL_RELAY": "20000"}}

    error, statuses = _refusal([relay, _OTHER])

    assert "no free session port for 2" in str(error)
    assert statuses == ["started", "failed"]


def test_dead_hook_reserves_its_port_and_drops_its_advertisement_from_the_hosted_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.ssh_auth_hooks.SESSION_PORT_RANGE", range(20000, 20003))
    relay = {**_RELAY, "local_port": 20000, "remote_port": 20000,
             "env": {"LC_GIT_CREDENTIAL_RELAY": "20000"}}

    plan = _plan([relay, _OTHER], own_forwards=True, rng=random.Random(0),
                 port_alive=lambda p: p != 7100)

    # 20000 is live and 20001 is the dead hook's declared port: only 20002 is free.
    assert [f.port for f in plan.owned] == [20002]
    assert plan.omit_env == {"OTHER_PORT"}
    connection_env = {**plan.env}
    assert plan.hosted_env(connection_env) == {
        "LC_GIT_CREDENTIAL_RELAY": "20002", "OTHER_MODE": "tcp",
    }
    # The shared connection's wiring keeps every declared value.
    assert connection_env == {
        "LC_GIT_CREDENTIAL_RELAY": "20000", "OTHER_PORT": "20001", "OTHER_MODE": "tcp",
    }


def test_live_hook_whose_only_key_a_later_hook_overrides_is_refused() -> None:
    shadow = {"name": "shadow", "local_port": 7300, "remote_port": 7300,
              "env": {"LC_GIT_CREDENTIAL_RELAY": "7300"}}

    error, _ = _refusal([_RELAY, shadow])

    assert "'git-credential-relay'" in str(error) and "auth hook 'shadow'" in str(error)


def test_shared_key_with_a_second_advertising_key_rewrites_only_the_owner() -> None:
    relay = {**_RELAY, "env": {"LC_GIT_CREDENTIAL_RELAY": "7001", "RELAY_PORT": "7001"}}
    shadow = {"name": "shadow", "local_port": 7300, "remote_port": 7300,
              "env": {"LC_GIT_CREDENTIAL_RELAY": "7300"}}

    plan = _plan([relay, shadow], own_forwards=True, rng=random.Random(0))

    by_hook = {f.hook: f for f in plan.owned}
    assert by_hook["git-credential-relay"].keys == ("RELAY_PORT",)
    assert by_hook["shadow"].keys == ("LC_GIT_CREDENTIAL_RELAY",)


def test_explicit_override_pointing_elsewhere_is_kept_and_refused() -> None:
    error, _ = _refusal([_RELAY], explicit_env={"LC_GIT_CREDENTIAL_RELAY": "9999"})

    assert "the session's explicit env" in str(error)
    assert "9999" not in str(error)


def test_explicit_value_equal_to_the_declared_port_is_rewritten() -> None:
    plan = _plan([_RELAY], own_forwards=True,
                 explicit_env={"LC_GIT_CREDENTIAL_RELAY": "7001", "KEEP": "x"})

    [owned] = plan.owned
    env = plan.hosted_env({**plan.env, "LC_GIT_CREDENTIAL_RELAY": "7001", "KEEP": "x"})
    assert env == {"LC_GIT_CREDENTIAL_RELAY": str(owned.port), "KEEP": "x"}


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


def test_failed_forward_ports_reads_openssh_errors_and_warnings() -> None:
    stderr = (
        "Warning: remote port forwarding failed for listen port 21001\n"
        "Error: remote port forwarding failed for listen port 22002\n"
        "debug1: unrelated 23003\n"
    )
    assert failed_forward_ports(stderr) == {21001, 22002}
    assert failed_forward_ports("") == set()


def _far_side_bind(held: set[int], launched: list[int]) -> Any:
    async def launch(plan: AuthHookPlan) -> set[int]:
        launched.extend(f.port for f in plan.owned)
        failed = {f.port for f in plan.owned} & held
        # A profile's best-effort forward failing is not the plan's collision.
        return failed | {6000}
    return launch


@pytest.mark.asyncio
async def test_repeated_draw_across_launches_is_redrawn_after_a_confirmed_collision() -> None:
    first = _plan([_RELAY], own_forwards=True, rng=random.Random(7))
    held = {first.owned[0].port}  # another hosted session already holds it
    launched: list[int] = []
    tracker, _ = _tracker()

    # Same seed: the first draw repeats the other session's port.
    rng = random.Random(7)
    plan = await bind_owned_forwards(
        lambda excluded: _plan([_RELAY], own_forwards=True, exclude_ports=excluded, rng=rng),
        _far_side_bind(held, launched), tracker=tracker,
    )

    assert launched[0] in held
    assert plan.owned[0].port not in held and launched[-1] == plan.owned[0].port


@pytest.mark.asyncio
async def test_collisions_on_every_attempt_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_bridge.ssh_auth_hooks.SESSION_PORT_RANGE", range(20000, 20010))
    held = set(range(20000, 20010))
    launched: list[int] = []
    tracker, _ = _tracker()

    with pytest.raises(ConnectError) as ei:
        await bind_owned_forwards(
            lambda excluded: _plan([_RELAY], own_forwards=True, exclude_ports=excluded),
            _far_side_bind(held, launched), tracker=tracker, attempts=3,
        )

    assert ei.value.stage is ConnectStage.TARGET_AUTH_ENV and ei.value.retryable is False
    assert len(launched) == len(set(launched)) == 3


async def _echo_server(tag: bytes) -> asyncio.Server:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(tag + await reader.readline())
        await writer.drain()
        writer.close()
    return await asyncio.start_server(handle, host="127.0.0.1", port=0)


async def _ask(port: int) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"ping\n")
    await writer.drain()
    reply = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return reply


@pytest.mark.asyncio
async def test_port_alias_follows_the_live_port_without_a_restart() -> None:
    old, new = await _echo_server(b"old:"), await _echo_server(b"new:")
    live: dict[str, int | None] = {"port": old.sockets[0].getsockname()[1]}
    probe = await asyncio.start_server(lambda r, w: None, host="127.0.0.1", port=0)
    pinned = probe.sockets[0].getsockname()[1]
    probe.close()
    await probe.wait_closed()

    alias = await serve_port_alias(pinned, lambda: live["port"])
    try:
        assert await _ask(pinned) == b"old:ping\n"
        live["port"] = new.sockets[0].getsockname()[1]
        assert await _ask(pinned) == b"new:ping\n"
        live["port"] = None
        assert await _ask(pinned) == b""
    finally:
        for server in (alias, old, new):
            server.close()
            await server.wait_closed()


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
    # Neither the session port nor the hook env is persisted onto the target.
    assert target.env == {"LC_GIT_CREDENTIAL_RELAY": "7001"}


@pytest.mark.asyncio
async def test_hosted_launch_keeps_an_explicit_override_and_refuses_it(
    connected: MagicMock,
) -> None:
    target = _target()
    target.env = {"LC_GIT_CREDENTIAL_RELAY": "9999"}
    with patch("agent_bridge.transport.get_default_manager", return_value=connected), \
            pytest.raises(ConnectError) as ei:
        await prepare_ssh_launch(target, own_forwards=True)

    assert ei.value.stage is ConnectStage.TARGET_AUTH_ENV
    assert target.env == {"LC_GIT_CREDENTIAL_RELAY": "9999"}
    connected.ensure_connected.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_launch_without_persisted_env_still_advertises_its_port(
    connected: MagicMock,
) -> None:
    target = _target()
    target.env = {}
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        _, remote_cmd, [forward] = await prepare_ssh_launch(target, own_forwards=True)

    assert f"export LC_GIT_CREDENTIAL_RELAY={_owned_port(forward)}" in remote_cmd
    assert target.env == {}


@pytest.mark.asyncio
async def test_connection_launch_still_returns_the_declared_forwards(connected: MagicMock) -> None:
    with patch("agent_bridge.transport.get_default_manager", return_value=connected):
        _, remote_cmd, forwards = await prepare_ssh_launch(_target())

    assert forwards == ["-R 7001:127.0.0.1:7001"]
    assert "export LC_GIT_CREDENTIAL_RELAY=7001" in remote_cmd
