"""Regression tests for stale Windows container SSH broker recovery in agent-bridge."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ssh_manager import ConnectionManager, SSHConfig

from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
from agent_bridge.core_v2.mesh_profile import establish_owned_forward
from agent_bridge.core_v2.transport_builder import build_venue_transport
from agent_bridge.core_v2.transports import HostRegistration
from agent_bridge.session_host import container_ssh_refresh, container_transport, endpoints
from agent_bridge.session_host.container_transport import (
    ContainerTransport,
    build_container_spawner,
)
from agent_bridge.session_host.remote_reap import reap_far_side_host
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.transport import SpawnTarget

_CID_A = "a1b2c3d4e5f6" + ("0" * 52)
_CID_B = "f6e5d4c3b2a1" + ("9" * 52)
_ALIAS_A = f"agent-container-odsp-web-1-{_CID_A[:12]}"


class _FakeManager:
    def __init__(self) -> None:
        self.connected: list[tuple[str, SSHConfig]] = []
        self.exec_configs: list[tuple[str, str, SSHConfig]] = []
        self._active: dict[str, SSHConfig] = {}

    async def ensure_connected(self, name: str, source: Any, forwards: Any) -> None:
        cfg = source.get_ssh_config()
        self._active[name] = cfg
        self.connected.append((name, cfg))

    async def exec_command(
        self,
        name: str,
        command: str,
        *,
        timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> Any:
        self.exec_configs.append((name, command, self._active[name]))
        return SimpleNamespace(exit_code=0, stdout="ok", stderr="")


def _ssh_reply(config_file: str, *, container_id: str = _CID_A, host_alias: str = _ALIAS_A) -> bytes:
    return json.dumps({
        "name": "odsp-web-1",
        "container_id": container_id,
        "user": "vscode",
        "ssh": {
            "host_alias": host_alias,
            "hostname": None,
            "user": "vscode",
            "port": None,
            "identity_file": "C:/ssh/id_ed25519",
            "proxy_command": None,
            "config_file": config_file,
            "extra_options": {},
        },
    }).encode()


@pytest.mark.asyncio
async def test_long_lived_container_transport_refreshes_expired_broker_after_prior_exec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "odsp-web-1.config"
    cfg_file.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    ports = iter([22222, 33333])
    seen_commands: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        seen_commands.append(command)
        port = next(ports)
        cfg_file.write_text(f"Host {_ALIAS_A}\n    Port {port}\n", encoding="utf-8")
        return 0, _ssh_reply(str(cfg_file)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    manager = _FakeManager()
    transport = ContainerTransport(
        "odsp-web-1",
        {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(cfg_file),
            "proxy_command": None,
        },
        state_command=["agent-containers", "session-host-state", "odsp-web-1"],
        expected_instance=_CID_A,
        manager=cast(ConnectionManager, manager),
        refresh_ssh=True,
        route_fresh_ttl=0.0,
    )

    rc1, out1, _ = await transport.run("echo first")
    assert (rc1, out1) == (0, "ok")
    assert "Port 22222" in cfg_file.read_text(encoding="utf-8")

    # Simulate broker idle exit between commands while the transport stayed connected.
    rc2, out2, _ = await transport.run("echo second")
    assert (rc2, out2) == (0, "ok")
    assert "Port 33333" in cfg_file.read_text(encoding="utf-8")
    assert len(seen_commands) == 2
    assert seen_commands[0] == [
        "agent-containers",
        "session-host-ssh",
        "odsp-web-1",
        "--expected-instance",
        _CID_A,
        "--host-alias",
        _ALIAS_A,
    ]


@pytest.mark.asyncio
async def test_container_transport_ttl_avoids_redundant_refreshes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "odsp-web-1.config"
    cfg_file.write_text("Host " + _ALIAS_A + "\n    Port 22222\n", encoding="utf-8")
    calls: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        calls.append(command)
        return 0, _ssh_reply(str(cfg_file)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    transport = ContainerTransport(
        "odsp-web-1",
        {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(cfg_file),
            "proxy_command": None,
        },
        state_command=["agent-containers", "session-host-state", "odsp-web-1"],
        manager=cast(ConnectionManager, _FakeManager()),
        refresh_ssh=True,
        initially_fresh=True,
        route_fresh_ttl=60.0,
    )

    await transport.run("echo one")
    await transport.run("echo two")
    assert calls == []

    await transport.ensure_route(force=True)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_build_container_spawner_recovery_refreshes_stale_broker_and_pins_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "odsp-web-1.config"
    cfg_file.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    seen_commands: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        seen_commands.append(command)
        cfg_file.write_text(f"Host {_ALIAS_A}\n    Port 44444\n", encoding="utf-8")
        return 0, _ssh_reply(str(cfg_file)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    target = {
        "name": "odsp-web-1",
        "instance_id": _CID_A,
        "provider_command": ["agent-containers"],
        "ssh": {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(cfg_file),
            "proxy_command": None,
        },
    }
    spawner = build_container_spawner(target)
    assert isinstance(spawner._transport, ContainerTransport)
    spawner._transport._manager = cast(ConnectionManager, _FakeManager())

    assert spawner._transport.endpoint_extra()["expected_instance"] == _CID_A
    rc, _out, _err = await spawner._transport.run("echo recover")
    assert rc == 0
    assert len(seen_commands) == 1
    assert "--expected-instance" in seen_commands[0]
    assert _CID_A in seen_commands[0]
    assert "Port 44444" in cfg_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_indexed_end_reap_far_side_host_refreshes_stale_container_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    old_cfg = tmp_path / "old.config"
    new_cfg = tmp_path / "odsp-web-1.config"
    old_cfg.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    new_cfg.write_text("Host " + _ALIAS_A + "\n    Port 55555\n", encoding="utf-8")
    seen_refresh: list[list[str]] = []
    seen_ssh: list[tuple[list[str], SSHConfig]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        seen_refresh.append(command)
        return 0, _ssh_reply(str(new_cfg)), b""

    class _FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = json.dumps({"state": "gone", "reason": "host exited", "authority": "kept"})
            return f"{STOP_MARKER}{payload}\n".encode(), b""

    async def fake_create_ssh(*argv: str, config: SSHConfig, **kwargs: Any) -> _FakeProc:
        seen_ssh.append((list(argv), config))
        return _FakeProc()

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    monkeypatch.setattr(
        "agent_bridge.session_host.remote_reap.create_ssh_subprocess",
        fake_create_ssh,
    )

    endpoint = {
        "kind": "container",
        "container": "odsp-web-1",
        "expected_instance": _CID_A,
        "state_command": ["agent-containers", "session-host-state", "odsp-web-1"],
        "ssh": {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(old_cfg),
            "proxy_command": None,
        },
    }
    rec = SimpleNamespace(
        session_id="sess-1",
        boundary="container",
        nonce="abc123",
        state_file="/tmp/agent-bridge/host-sess-1.json",
        host_pid=101,
        child_pid=102,
    )

    assert await reap_far_side_host(rec, endpoint) is True
    assert len(seen_refresh) == 1
    assert seen_refresh[0][1] == "session-host-ssh"
    assert len(seen_ssh) == 1
    assert seen_ssh[0][1].config_file == str(new_cfg)

    # A refresh refusal (e.g. stopped/replaced container) keeps the inconclusive verdict.
    async def failing_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        return 1, b"", b"Container 'odsp-web-1' is not running"

    monkeypatch.setattr(container_transport, "_run_provider", failing_provider)
    assert await reap_far_side_host(rec, endpoint) is False


@pytest.mark.asyncio
async def test_core_v2_tunnel_and_relay_paths_refresh_container_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    old_cfg = tmp_path / "old.config"
    new_cfg = tmp_path / "live.config"
    old_cfg.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    new_cfg.write_text("Host " + _ALIAS_A + "\n    Port 60001\n", encoding="utf-8")
    seen_refresh: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        seen_refresh.append(command)
        return 0, _ssh_reply(str(new_cfg)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    target = SpawnTarget(
        type="command",
        cwd="/workspaces/repo",
        container={
            "name": "odsp-web-1",
            "instance_id": _CID_A,
            "provider_command": ["agent-containers"],
            "state_command": ["agent-containers", "session-host-state", "odsp-web-1"],
            "reverse_forwards": ["9857:127.0.0.1:9857"],
            "ssh": {
                "host_alias": _ALIAS_A,
                "user": "vscode",
                "identity_file": "C:/ssh/id_ed25519",
                "config_file": str(old_cfg),
                "proxy_command": None,
            },
        },
    )
    venue = build_venue_transport(
        "sess-v2",
        {"cwd": "/workspaces/repo", "target": json.loads(target.to_json())},
    )
    assert isinstance(venue, DriverRemoteVenueTransport)

    seen_forward_configs: list[SSHConfig] = []

    class _FakeForward:
        async def establish(self) -> int:
            return 45678

        async def cancel(self) -> None:
            pass

    def fake_forward_factory(cfg: SSHConfig, remote_port: int) -> _FakeForward:
        seen_forward_configs.append(cfg)
        return _FakeForward()

    seen_relay_configs: list[SSHConfig] = []

    class _FakeRelay:
        retired = False

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    def fake_relay_factory(cfg: SSHConfig, specs: list[str]) -> list[_FakeRelay]:
        seen_relay_configs.append(cfg)
        return [_FakeRelay()]

    venue._forward_factory = fake_forward_factory
    venue._relay_factory = fake_relay_factory
    reg = HostRegistration(
        session_id="sess-v2",
        launch_id="launch-1",
        remote_port=52000,
        host_pid=200,
        protocol_version=2,
        host_start_ticks=10,
        boot_id="boot-1",
    )

    # 1. Tunnel establish calls ensure_route() before ssh_config().
    await establish_owned_forward(venue, reg)
    assert len(seen_refresh) == 1
    assert seen_forward_configs[0].config_file == str(new_cfg)

    # 2. Relay setup also calls ensure_route() before ssh_config().
    venue._transport._route_verified_at = None
    await venue.ensure_relays()
    assert len(seen_refresh) == 2
    assert seen_relay_configs[0].config_file == str(new_cfg)


@pytest.mark.asyncio
async def test_autonomous_relay_reconnect_gate_refreshes_broker_and_retires_on_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    old_cfg = tmp_path / "old.config"
    new_cfg = tmp_path / "live.config"
    old_cfg.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    new_cfg.write_text("Host " + _ALIAS_A + "\n    Port 61111\n", encoding="utf-8")
    state_reply: list[tuple[int, bytes, bytes]] = []
    ssh_calls: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        if "session-host-state" in command:
            return state_reply.pop(0)
        ssh_calls.append(command)
        return 0, _ssh_reply(str(new_cfg)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    endpoint = {
        "kind": "container",
        "container": "odsp-web-1",
        "expected_instance": _CID_A,
        "state_command": ["agent-containers", "session-host-state", "odsp-web-1"],
        "reverse_forwards": ["9857:127.0.0.1:9857"],
        "ssh": {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(old_cfg),
            "proxy_command": None,
        },
    }
    relays = endpoints.relay_forwards_from_endpoint(endpoint)
    assert len(relays) == 1
    gate = relays[0]._reconnect_gate
    assert gate is not None

    # Running with matching container ID -> refreshes config and updates relay._config.
    state_reply.append((
        0,
        json.dumps({"name": "odsp-web-1", "running": True, "container_id": _CID_A}).encode(),
        b"",
    ))
    assert await gate() is True
    assert len(ssh_calls) == 1
    assert relays[0]._config.config_file == str(new_cfg)

    # Confirmed stopped -> returns False (retire supervisor) without touching SSH broker.
    state_reply.append((
        0,
        json.dumps({"name": "odsp-web-1", "running": False, "container_id": _CID_A}).encode(),
        b"",
    ))
    assert await gate() is False
    assert len(ssh_calls) == 1

    # Confirmed replaced with different container ID -> returns False (retire).
    state_reply.append((
        0,
        json.dumps({"name": "odsp-web-1", "running": True, "container_id": _CID_B}).encode(),
        b"",
    ))
    assert await gate() is False
    assert len(ssh_calls) == 1

    # Inconclusive provider failure -> raises ConnectionError (retry later).
    state_reply.append((1, b"", b"docker daemon busy"))
    with pytest.raises(ConnectionError, match="container state query failed"):
        await gate()

    # Transient states (paused, restarting) and malformed replies must raise
    # retryable ConnectionError instead of permanently retiring supervision.
    for transient in ("paused", "restarting"):
        state_reply.append((
            0,
            json.dumps({
                "name": "odsp-web-1",
                "running": False,
                "state": transient,
                "status": transient,
                "container_id": _CID_A,
            }).encode(),
            b"",
        ))
        with pytest.raises(ConnectionError, match="transient state"):
            await gate()

    for malformed in (
        {"name": "odsp-web-1", "container_id": _CID_A},
        {"name": "odsp-web-1", "running": "false", "container_id": _CID_A},
        {"name": "odsp-web-1", "running": False, "state": "unknown-status", "container_id": _CID_A},
    ):
        state_reply.append((0, json.dumps(malformed).encode(), b""))
        with pytest.raises(ConnectionError):
            await gate()


@pytest.mark.asyncio
async def test_forward_refresh_and_prepare_update_container_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    old_cfg = tmp_path / "old.config"
    new_cfg = tmp_path / "live.config"
    old_cfg.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    new_cfg.write_text("Host " + _ALIAS_A + "\n    Port 62222\n", encoding="utf-8")

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        return 0, _ssh_reply(str(new_cfg)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    endpoint = {
        "kind": "container",
        "container": "odsp-web-1",
        "expected_instance": _CID_A,
        "state_command": ["agent-containers", "session-host-state", "odsp-web-1"],
        "ssh": {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(old_cfg),
            "proxy_command": None,
        },
    }
    prepared = await endpoints.prepare_endpoint_for_connect(endpoint)
    assert prepared["ssh"]["config_file"] == str(new_cfg)

    forward = SimpleNamespace(_config=endpoints.ssh_config_from_endpoint(endpoint))
    updated = await endpoints.refresh_forward_endpoint_env(forward, endpoint)
    assert forward._config.config_file == str(new_cfg)
    assert updated["ssh"]["config_file"] == str(new_cfg)


@pytest.mark.asyncio
async def test_refresh_rejects_conflicting_pins_mismatched_reply_and_falls_back_on_legacy_cli() -> None:
    base = SSHConfig(
        host_alias=_ALIAS_A,
        user="vscode",
        identity_file="C:/ssh/id_ed25519",
        config_file="C:/ssh/odsp-web-1.config",
        proxy_command=None,
    )

    with pytest.raises(RuntimeError, match="Conflicting container instance pins"):
        container_ssh_refresh.build_container_ssh_refresh_command(
            "odsp-web-1",
            state_command=["agent-containers", "session-host-state", "odsp-web-1", "--expected-instance", _CID_A],
            expected_instance=_CID_B,
            host_alias=_ALIAS_A,
        )

    with pytest.raises(RuntimeError, match="Conflicting container identity pins"):
        container_ssh_refresh.build_container_ssh_refresh_command(
            "odsp-web-1",
            state_command=["agent-containers", "session-host-state", "odsp-web-1"],
            expected_instance=_CID_B,
            host_alias=_ALIAS_A,
        )

    async def mismatched_reply(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        return 0, _ssh_reply("C:/ssh/odsp-web-1.config", container_id=_CID_B, host_alias=_ALIAS_A), b""

    with pytest.raises(RuntimeError, match="mismatched identity"):
        await container_ssh_refresh.refresh_container_ssh_config(
            "odsp-web-1",
            base,
            state_command=["agent-containers", "session-host-state", "odsp-web-1"],
            run_provider=mismatched_reply,
        )

    # Full 64-hex pin (including from state_command) rejects a different full ID
    # even when the 12-hex prefix matches, and rejects omitted container_id.
    same_prefix_different_id = _CID_A[:12] + ("f" * 52)

    async def prefix_collision_reply(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        return 0, _ssh_reply("C:/ssh/odsp-web-1.config", container_id=same_prefix_different_id, host_alias=_ALIAS_A), b""

    with pytest.raises(RuntimeError, match="expected full instance"):
        await container_ssh_refresh.refresh_container_ssh_config(
            "odsp-web-1",
            base,
            state_command=[
                "agent-containers", "session-host-state", "odsp-web-1",
                "--expected-instance", _CID_A,
            ],
            run_provider=prefix_collision_reply,
        )

    async def omitted_id_reply(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        raw = json.loads(_ssh_reply("C:/ssh/odsp-web-1.config").decode())
        raw.pop("container_id", None)
        return 0, json.dumps(raw).encode(), b""

    with pytest.raises(RuntimeError, match="invalid container_id"):
        await container_ssh_refresh.refresh_container_ssh_config(
            "odsp-web-1",
            base,
            state_command=["agent-containers", "session-host-state", "odsp-web-1"],
            run_provider=omitted_id_reply,
        )

    async def legacy_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        return 2, b"", b"agent-containers: error: argument command: invalid choice: 'session-host-ssh'"

    fallback = await container_ssh_refresh.refresh_container_ssh_config(
        "odsp-web-1",
        base,
        state_command=["agent-containers", "session-host-state", "odsp-web-1"],
        run_provider=legacy_provider,
    )
    assert fallback == base

    # POSIX ProxyCommand config needs no broker refresh and never invokes the provider.
    posix_cfg = SSHConfig(
        host_alias=_ALIAS_A,
        user="vscode",
        identity_file="/ssh/id_ed25519",
        config_file="/ssh/odsp-web-1.config",
        proxy_command="docker exec -i -u root odsp-web-1 /usr/sbin/sshd -i -e",
    )

    async def fail_provider(*args: Any, **kwargs: Any) -> tuple[int, bytes, bytes]:
        raise AssertionError("POSIX ProxyCommand should not invoke session-host-ssh")

    assert (
        await container_ssh_refresh.refresh_container_ssh_config(
            "odsp-web-1",
            posix_cfg,
            state_command=["agent-containers", "session-host-state", "odsp-web-1"],
            run_provider=fail_provider,
        )
        == posix_cfg
    )


@pytest.mark.asyncio
async def test_core_v2_provider_only_container_derives_pinned_state_command_for_reconnect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "odsp-web-1.config"
    cfg_file.write_text("Host " + _ALIAS_A + "\n    Port 11111\n", encoding="utf-8")
    seen_commands: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        seen_commands.append(command)
        if "session-host-state" in command:
            return 0, json.dumps({
                "name": "odsp-web-1", "running": True, "container_id": _CID_A,
            }).encode(), b""
        return 0, _ssh_reply(str(cfg_file)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)

    # 1. Driver-backed metadata with execution_runtime carries both
    # --expected-instance and --expected-runtime so prepared_handle() accepts it.
    driver_target = SpawnTarget(
        type="command",
        cwd="/workspaces/repo",
        container={
            "name": "odsp-web-1",
            "instance_id": _CID_A,
            "execution_runtime": "driver:podman/odsp@0123456789abcdef",
            "provider_command": ["agent-containers"],
            "ssh": {
                "host_alias": _ALIAS_A,
                "user": "vscode",
                "identity_file": "C:/ssh/id_ed25519",
                "config_file": str(cfg_file),
                "proxy_command": None,
            },
        },
    )
    venue = build_venue_transport(
        "sess-v2-driver",
        {"cwd": "/workspaces/repo", "target": json.loads(driver_target.to_json())},
    )
    assert isinstance(venue, DriverRemoteVenueTransport)
    assert isinstance(venue._transport, ContainerTransport)
    assert await venue._transport.reconnect_allowed() is True
    assert seen_commands[0] == [
        "agent-containers", "session-host-state", "odsp-web-1",
        "--expected-instance", _CID_A,
        "--expected-runtime", "driver:podman/odsp@0123456789abcdef",
    ]
    assert seen_commands[1][1] == "session-host-ssh"

    # 2. Legacy provider-only metadata without execution_runtime omits
    # --expected-instance on session-host-state (avoiding prepared_handle()
    # rejection on driver members) while still pinning container_id on the reply.
    seen_commands.clear()
    legacy_target = SpawnTarget(
        type="command",
        cwd="/workspaces/repo",
        container={
            "name": "odsp-web-1",
            "instance_id": _CID_A,
            "provider_command": ["agent-containers"],
            "ssh": {
                "host_alias": _ALIAS_A,
                "user": "vscode",
                "identity_file": "C:/ssh/id_ed25519",
                "config_file": str(cfg_file),
                "proxy_command": None,
            },
        },
    )
    legacy_venue = build_venue_transport(
        "sess-v2-legacy",
        {"cwd": "/workspaces/repo", "target": json.loads(legacy_target.to_json())},
    )
    assert isinstance(legacy_venue, DriverRemoteVenueTransport)
    assert isinstance(legacy_venue._transport, ContainerTransport)
    assert await legacy_venue._transport.reconnect_allowed() is True
    assert seen_commands[0] == ["agent-containers", "session-host-state", "odsp-web-1"]
    assert seen_commands[1][1] == "session-host-ssh"


@pytest.mark.asyncio
async def test_healthy_15s_polling_reuses_ssh_activity_and_invalidates_on_transport_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "odsp-web-1.config"
    cfg_file.write_text("Host " + _ALIAS_A + "\n    Port 55555\n", encoding="utf-8")
    now = [1000.0]
    provider_calls: list[list[str]] = []

    async def fake_provider(command: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
        provider_calls.append(command)
        return 0, _ssh_reply(str(cfg_file)), b""

    monkeypatch.setattr(container_transport, "_run_provider", fake_provider)
    monkeypatch.setattr("agent_bridge.session_host.container_transport.time.monotonic", lambda: now[0])
    monkeypatch.setattr("agent_bridge.session_host.endpoints.time.monotonic", lambda: now[0])

    # 1. Transport-backed 15s polling reuses successful SSH activity with 0 extra
    # provider calls across 5 ticks (75s > 60s TTL), then refreshes on exit 255.
    exec_rcs = [0, 0, 0, 0, 0, 255, 0]

    class _SeqManager(_FakeManager):
        async def exec_command(
            self, name: str, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
        ) -> Any:
            return SimpleNamespace(exit_code=exec_rcs.pop(0), stdout="OK", stderr="")

    transport = ContainerTransport(
        "odsp-web-1",
        {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(cfg_file),
            "proxy_command": None,
        },
        state_command=["agent-containers", "session-host-state", "odsp-web-1"],
        expected_instance=_CID_A,
        manager=cast(ConnectionManager, _SeqManager()),
        refresh_ssh=True,
    )
    for _ in range(5):
        rc, _out, _err = await transport.run("ping")
        assert rc == 0
        now[0] += 15.0
    assert len(provider_calls) == 1

    # SSH transport failure (exit 255) invalidates the cache so the next call refreshes.
    rc_fail, _out, _err = await transport.run("ping")
    assert rc_fail == 255
    assert len(provider_calls) == 1
    rc_after, _out, _err = await transport.run("ping")
    assert rc_after == 0
    assert len(provider_calls) == 2

    # 2. Endpoint serving probe factory reuses successful SSH probes across 15s
    # monitor ticks with 1 initial refresh, and forces one refresh+retry on exit 255.
    provider_calls.clear()
    probe_rcs = [0, 0, 0, 0, 255, 0]

    class _FakeProbeProc:
        def __init__(self, rc: int) -> None:
            self.returncode = rc

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"OK\n" if self.returncode == 0 else b""), b""

    async def fake_probe_ssh(*argv: str, config: SSHConfig, **kwargs: Any) -> _FakeProbeProc:
        return _FakeProbeProc(probe_rcs.pop(0))

    monkeypatch.setattr(endpoints, "create_ssh_subprocess", fake_probe_ssh)
    endpoint = {
        "kind": "container",
        "container": "odsp-web-1",
        "expected_instance": _CID_A,
        "state_command": ["agent-containers", "session-host-state", "odsp-web-1"],
        "ssh": {
            "host_alias": _ALIAS_A,
            "user": "vscode",
            "identity_file": "C:/ssh/id_ed25519",
            "config_file": str(cfg_file),
            "proxy_command": None,
        },
    }
    probe = endpoints.endpoint_serving_probe_factory(endpoint, fail_open=False)(9857)
    for _ in range(4):
        assert await probe() is True
        now[0] += 15.0
    assert len(provider_calls) == 1

    # Simulated broker exit mid-window (exit 255) invalidates warm cache, refreshes
    # once via session-host-ssh, and succeeds on the single idempotent retry.
    assert await probe() is True
    assert len(provider_calls) == 2

    # If the warm-cache exit-255 retry itself raises, do NOT trigger a third attempt.
    ssh_attempts = 0

    async def exit255_then_raise(*argv: str, config: SSHConfig, **kwargs: Any) -> _FakeProbeProc:
        nonlocal ssh_attempts
        ssh_attempts += 1
        if ssh_attempts == 1:
            return _FakeProbeProc(255)
        raise OSError("retry transport failure")

    monkeypatch.setattr(endpoints, "create_ssh_subprocess", exit255_then_raise)
    with pytest.raises(OSError, match="retry transport failure"):
        await probe()
    assert ssh_attempts == 2
    assert len(provider_calls) == 3
