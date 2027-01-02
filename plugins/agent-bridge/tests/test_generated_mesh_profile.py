"""Generated-profile admission and exact SSH argument custody, without real SSH."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_bridge.core_v2 import mesh_profile
from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
from agent_bridge.core_v2.facade_compat import _FacadeCompatMixin
from agent_bridge.core_v2.transport_builder import build_venue_transport
from agent_bridge.core_v2.transports import HostRegistration, TransportUnavailableError
from agent_bridge.session_host import far_side_client
from agent_bridge.session_host import ssh_transport
from agent_bridge.session_host.ssh_destination import SshDestinationError, SshTransportError
from agent_bridge.session_host.ssh_remote_scripts import HOME_COMMAND, HOME_END_MARKER
from ssh_manager import SSHConfig, build_forward_ssh_args, build_remote_exec_args
from ssh_manager.generated_profile import GeneratedHostProfile

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX profile custody")

_ALIAS = "fixture-route"
_ORIGINAL = (
    b"Host fixture-route\n  HostName original.example.com\n  User fixture\n"
    b"  IdentityFile ~/.ssh/fixture-original\n  StrictHostKeyChecking accept-new\n"
)
_REPLACEMENT = _ORIGINAL.replace(b"original", b"replacement")
_MACHINE = "3" * 32


class _Manager:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.config: SSHConfig | None = None
        self.disconnect = AsyncMock()

    async def ensure_connected(self, _key: str, source: Any, *_args: Any, **_kwargs: Any) -> None:
        self.config = source.get_ssh_config()

    async def exec_command(self, key: str, command: str, **kwargs: Any) -> Any:
        raise AssertionError("test must install a fake argv observer")


@pytest.mark.asyncio
async def test_profile_swap_after_admission_cannot_change_commands_forward_or_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "mutable-generated-profile"
    source.write_bytes(_ORIGINAL)
    seen: list[tuple[str, list[str]]] = []
    peer = _MACHINE

    def source_export(alias: str) -> dict[str, Any]:
        assert alias == _ALIAS
        return GeneratedHostProfile(alias, "a" * 64, source.read_bytes()).payload()

    async def exec_command(manager: _Manager, _key: str, command: str, **kwargs: Any) -> Any:
        config = manager.config
        assert config is not None
        argv = build_remote_exec_args(config, command)
        copy = Path(argv[argv.index("-F") + 1])
        assert copy != source and copy.read_bytes() == _ORIGINAL
        assert not any(option.startswith("StrictHostKeyChecking=") for option in argv)
        assert b"StrictHostKeyChecking accept-new" in copy.read_bytes()
        assert "ForwardAgent=no" in argv
        assert "ForkAfterAuthentication=no" in argv
        seen.append((command, argv))
        output = f"/home/fixture\n{peer}\n{HOME_END_MARKER}" if command == HOME_COMMAND else "fixture-ok"
        return SimpleNamespace(exit_code=0, stdout=output, stderr="")

    monkeypatch.setattr(mesh_profile, "_read_owner_export", source_export)
    monkeypatch.setattr(ssh_transport, "ConnectionManager", _Manager)
    monkeypatch.setattr(_Manager, "exec_command", exec_command)
    meta: dict[str, Any] = {
        "target": {"type": "ssh", "host": _ALIAS, "cwd": "/home/fixture"},
        mesh_profile.KEY: {"untrusted": "caller input"},
    }
    await mesh_profile.prepare_mesh_profile(meta)
    assert meta[mesh_profile.IDENTITY_KEY] == ["/home/fixture", _MACHINE]
    source.write_bytes(_REPLACEMENT)

    owner = build_venue_transport("fixture-session", meta)
    assert isinstance(owner, DriverRemoteVenueTransport)
    remote = owner._transport
    assert isinstance(remote, ssh_transport.MeshSshTransport)
    await remote.ensure_route()
    for command in ("fixture-ready", "fixture-launch", "fixture-stop"):
        assert (await remote.run(command))[1] == "fixture-ok"
    argv = build_forward_ssh_args(remote.ssh_config(), 40401, 40402)
    assert argv[-1] == _ALIAS and "ClearAllForwardings=yes" not in argv
    assert Path(argv[argv.index("-F") + 1]).read_bytes() == _ORIGINAL
    assert len(seen) == 5

    with pytest.raises(TransportUnavailableError, match="Recorded generated mesh profile"):
        build_venue_transport("fixture-session", {"target": meta["target"]})
    peer = "4" * 32
    recovered_owner = build_venue_transport("fixture-session", meta)
    assert isinstance(recovered_owner, DriverRemoteVenueTransport)
    recovered = recovered_owner._transport
    assert isinstance(recovered, ssh_transport.MeshSshTransport)
    with pytest.raises(SshDestinationError, match="different recorded target"):
        await recovered.ensure_route()
    assert seen[-1][0] == HOME_COMMAND


@pytest.mark.parametrize("options", [
    b"  RemoteForward 1234\n", b"  ForwardAgent yes\n", b"  ForkAfterAuthentication yes\n",
    b"Match exec fixture\n", b"  ProxyCommand fixture\n", b"  ProxyJump fixture\n", b"  Include fixture\n",
    b"  HostName replacement.example.com\n",
])
def test_unowned_directives_are_refused_before_config_creation(options: bytes) -> None:
    with pytest.raises(ValueError, match="Unsupported generated SSH profile"):
        GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL + options).payload()


@pytest.mark.asyncio
async def test_missing_generated_proof_refuses_before_registering_a_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_alias: str) -> dict[str, Any]:
        raise TransportUnavailableError("Fixture alias is unattributed")

    monkeypatch.setattr(mesh_profile, "_read_owner_export", refuse)
    registry = SimpleNamespace(get=lambda _sid: None, is_ended=lambda _sid: False, upsert=Mock())
    facade = cast(_FacadeCompatMixin, SimpleNamespace(
        _registry=registry, _legacy=SimpleNamespace(get_session=lambda _sid: None),
        _transport_factory=build_venue_transport,
    ))
    with pytest.raises(TransportUnavailableError, match="unattributed"):
        await _FacadeCompatMixin._register_prepared_session(
            facade, "fixture-session", {
                "target": {"type": "ssh", "host": _ALIAS},
                mesh_profile.KEY: GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL).payload(),
            }, "/home/fixture",
        )
    registry.upsert.assert_not_called()


@pytest.mark.asyncio
async def test_generated_transport_refuses_each_replacement_forward_before_host_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL)
    meta = {
        "target": {"type": "ssh", "host": _ALIAS, "cwd": "/home/fixture"},
        mesh_profile.KEY: profile.payload(),
        mesh_profile.IDENTITY_KEY: ["/home/fixture", _MACHINE],
    }
    command_probes: list[str] = []

    async def exec_command(manager: _Manager, _key: str, command: str, **kwargs: Any) -> Any:
        command_probes.append(command)
        return SimpleNamespace(exit_code=0, stdout=f"/home/fixture\n{_MACHINE}\n{HOME_END_MARKER}", stderr="")

    monkeypatch.setattr(ssh_transport, "ConnectionManager", _Manager)
    monkeypatch.setattr(_Manager, "exec_command", exec_command)
    owner = build_venue_transport("fixture-session", meta)
    assert isinstance(owner, DriverRemoteVenueTransport)
    reg = HostRegistration(
        "fixture-session", "a" * 32, 40402, 4242, 50,
        "00000000-0000-4000-8000-000000000001",
    )
    owner.register_secret(reg.session_id, reg.launch_id, "b" * 64)
    forwards: list[Any] = []

    def forward(config: SSHConfig, port: int) -> Any:
        assert config.config_file is not None and Path(config.config_file).read_bytes() == _ORIGINAL
        assert port == reg.remote_port
        local_port = 40500 + len(forwards)
        fixture = SimpleNamespace(establish=AsyncMock(return_value=local_port), cancel=AsyncMock())
        forwards.append(fixture)
        return fixture

    different_peer = "rejected"

    async def inspect(_host: str, port: int, auth: Any, expected: Any) -> dict[str, str]:
        assert expected.port == reg.remote_port and expected.host_pid == reg.host_pid
        assert expected.boot_id == reg.boot_id and auth.launch_id == reg.launch_id
        return {"state": "responsive" if port == 40500 else different_peer}

    monkeypatch.setattr(owner, "_forward_factory", forward)
    monkeypatch.setattr(far_side_client, "inspect", inspect)
    stop = AsyncMock()
    monkeypatch.setattr(far_side_client, "terminate", stop)
    original = await owner.open_tunnel(reg)
    await original.close()
    with pytest.raises(TransportUnavailableError, match="did not authenticate"):
        await owner.open_tunnel(reg)
    with pytest.raises(TransportUnavailableError, match="did not authenticate"):
        await owner.stop_host(reg)
    different_peer = "unavailable"
    verified_absence = AsyncMock(return_value=[])
    monkeypatch.setattr(owner, "list_registrations", verified_absence)
    assert await owner.stop_host(reg)
    verified_absence.assert_awaited_once_with(reg.session_id)
    stop.assert_not_awaited()
    assert command_probes == [HOME_COMMAND]
    assert len(forwards) == 4
    for fixture in forwards:
        fixture.cancel.assert_awaited_once()


@pytest.mark.asyncio
async def test_rejected_forward_must_settle_before_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL)
    meta = {
        "target": {"type": "ssh", "host": _ALIAS, "cwd": "/home/fixture"},
        mesh_profile.KEY: profile.payload(),
        mesh_profile.IDENTITY_KEY: ["/home/fixture", _MACHINE],
    }
    monkeypatch.setattr(ssh_transport.MeshSshTransport, "ensure_route", AsyncMock())
    owner = build_venue_transport("fixture-session", meta)
    assert isinstance(owner, DriverRemoteVenueTransport)
    reg = HostRegistration(
        "fixture-session", "a" * 32, 40402, 4242, 50,
        "00000000-0000-4000-8000-000000000001",
    )
    owner.register_secret(reg.session_id, reg.launch_id, "b" * 64)
    rejected = SimpleNamespace(
        establish=AsyncMock(return_value=40500),
        cancel=AsyncMock(side_effect=[OSError(), OSError(), None]),
    )
    replacement = SimpleNamespace(establish=AsyncMock(return_value=40501), cancel=AsyncMock())
    factory = Mock(side_effect=[rejected, replacement])
    monkeypatch.setattr(owner, "_forward_factory", factory)
    proof = AsyncMock(side_effect=[{"state": "rejected"}, {"state": "responsive"}])
    monkeypatch.setattr(far_side_client, "inspect", proof)

    with pytest.raises(TransportUnavailableError, match="did not authenticate"):
        await owner.open_tunnel(reg)
    with pytest.raises(TransportUnavailableError, match="pending-tunnel-cleanup"):
        await owner.open_tunnel(reg)
    assert factory.call_count == 1 and proof.await_count == 1
    reopened = await owner.open_tunnel(reg)
    await reopened.close()
    assert rejected.cancel.await_count == 3 and factory.call_count == 2 and proof.await_count == 2
    replacement.cancel.assert_awaited_once()


@pytest.mark.asyncio
async def test_driver_teardown_retains_profile_until_deferred_command_and_forward_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL)
    meta = {
        "target": {"type": "ssh", "host": _ALIAS, "cwd": "/home/fixture"},
        mesh_profile.KEY: profile.payload(),
        mesh_profile.IDENTITY_KEY: ["/home/fixture", _MACHINE],
    }
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def exec_command(manager: _Manager, _key: str, command: str, **kwargs: Any) -> Any:
        if command == HOME_COMMAND:
            return SimpleNamespace(exit_code=0, stdout=f"/home/fixture\n{_MACHINE}\n{HOME_END_MARKER}", stderr="")
        entered.set()
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    monkeypatch.setattr(ssh_transport, "ConnectionManager", _Manager)
    monkeypatch.setattr(_Manager, "exec_command", exec_command)
    owner = build_venue_transport("fixture-session", meta)
    assert isinstance(owner, DriverRemoteVenueTransport)
    remote = owner._transport
    assert isinstance(remote, ssh_transport.MeshSshTransport)
    config = remote.ssh_config()
    assert config.config_file is not None
    copy = Path(config.config_file)
    reg = HostRegistration(
        "fixture-session", "a" * 32, 40402, 4242, 50,
        "00000000-0000-4000-8000-000000000001",
    )
    owner.register_secret(reg.session_id, reg.launch_id, "b" * 64)
    forward = SimpleNamespace(establish=AsyncMock(return_value=40500), cancel=AsyncMock())
    monkeypatch.setattr(owner, "_forward_factory", Mock(return_value=forward))
    monkeypatch.setattr(far_side_client, "inspect", AsyncMock(return_value={"state": "responsive"}))
    await owner.open_tunnel(reg)
    close_remote = remote.aclose

    async def bounded_close(_timeout: float, **kwargs: Any) -> bool:
        return await close_remote(timeout=.01, **kwargs)

    monkeypatch.setattr(remote, "aclose", bounded_close)
    command = asyncio.create_task(remote.run("fixture-held-command", timeout=.10))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(SshTransportError, match="timed out"):
            await command
        await asyncio.wait_for(cancelled.wait(), 1)
        with pytest.raises(TransportUnavailableError, match="generated-forward-cleanup-pending"):
            await owner.aclose()
        assert copy.read_bytes() == _ORIGINAL
        forward.cancel.assert_not_awaited()
        cast(_Manager, remote._manager).disconnect.assert_not_awaited()
        with pytest.raises(TransportUnavailableError, match="forward-owner-closing"):
            await owner.open_tunnel(reg)
    finally:
        release.set()
        await close_remote()
    assert not copy.parent.exists()
    forward.cancel.assert_awaited_once()
    cast(_Manager, remote._manager).disconnect.assert_awaited_once_with(
        remote._key, redact_diagnostics=True, require_exit=True,
    )


@pytest.mark.asyncio
async def test_cancelled_venue_close_still_settles_forward_and_private_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL)
    owner = build_venue_transport("fixture-session", {
        "target": {"type": "ssh", "host": _ALIAS, "cwd": "/home/fixture"},
        mesh_profile.KEY: profile.payload(),
        mesh_profile.IDENTITY_KEY: ["/home/fixture", _MACHINE],
    })
    assert isinstance(owner, DriverRemoteVenueTransport)
    remote = owner._transport
    assert isinstance(remote, ssh_transport.MeshSshTransport)
    config = remote.ssh_config()
    assert config.config_file is not None
    copy = Path(config.config_file)
    reg = HostRegistration(
        "fixture-session", "a" * 32, 40402, 4242, 50,
        "00000000-0000-4000-8000-000000000001",
    )
    owner.register_secret(reg.session_id, reg.launch_id, "b" * 64)
    entered, release = asyncio.Event(), asyncio.Event()

    async def establish() -> int:
        entered.set()
        await release.wait()
        return 40500

    forward = SimpleNamespace(establish=establish, cancel=AsyncMock())
    monkeypatch.setattr(remote, "ensure_route", AsyncMock())
    monkeypatch.setattr(owner, "_forward_factory", Mock(return_value=forward))
    monkeypatch.setattr(far_side_client, "inspect", AsyncMock(return_value={"state": "responsive"}))
    opened = asyncio.create_task(owner.open_tunnel(reg))
    await asyncio.wait_for(entered.wait(), 1)
    closing = asyncio.create_task(owner.aclose())
    try:
        while owner._close_task is None:
            await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert copy.is_file()
        forward.cancel.assert_not_awaited()
    finally:
        release.set()
        with pytest.raises(TransportUnavailableError, match="forward-owner-closing"):
            await opened
        if owner._close_task is not None:
            await asyncio.wait_for(asyncio.shield(owner._close_task), 2)
    assert not copy.parent.exists()
    forward.cancel.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_late", [False, True])
async def test_venue_close_retries_forward_failure_after_its_deadline(
    monkeypatch: pytest.MonkeyPatch, fails_late: bool,
) -> None:
    profile = GeneratedHostProfile(_ALIAS, "a" * 64, _ORIGINAL)
    owner = build_venue_transport("fixture-session", {
        "target": {"type": "ssh", "host": _ALIAS, "cwd": "/home/fixture"},
        mesh_profile.KEY: profile.payload(),
        mesh_profile.IDENTITY_KEY: ["/home/fixture", _MACHINE],
    })
    assert isinstance(owner, DriverRemoteVenueTransport)
    remote = owner._transport
    assert isinstance(remote, ssh_transport.MeshSshTransport)
    config = remote.ssh_config()
    assert config.config_file is not None
    copy = Path(config.config_file)
    reg = HostRegistration(
        "fixture-session", "a" * 32, 40402, 4242, 50,
        "00000000-0000-4000-8000-000000000001",
    )
    owner.register_secret(reg.session_id, reg.launch_id, "b" * 64)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def cancel() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
            if fails_late:
                raise OSError("fixture close failed after deadline")

    forward = SimpleNamespace(establish=AsyncMock(return_value=40500), cancel=cancel)
    monkeypatch.setattr(remote, "ensure_route", AsyncMock())
    monkeypatch.setattr(owner, "_forward_factory", Mock(return_value=forward))
    monkeypatch.setattr(far_side_client, "inspect", AsyncMock(return_value={"state": "responsive"}))
    await owner.open_tunnel(reg)
    close_remote = remote.aclose

    async def bounded_close(_timeout: float, **kwargs: Any) -> bool:
        return await close_remote(timeout=.01 if calls < 1 else 1, **kwargs)

    monkeypatch.setattr(remote, "aclose", bounded_close)
    try:
        with pytest.raises(TransportUnavailableError, match="generated-forward-cleanup-pending"):
            await owner.aclose()
        await asyncio.wait_for(entered.wait(), 1)
        assert copy.is_file() and owner._close_task is not None and owner._close_task.done()
        retirement = remote._cleanup._retirement
        assert retirement is not None and not retirement.done()
        release.set()
        if fails_late:
            with pytest.raises(OSError, match="fixture close failed"):
                await asyncio.wait_for(asyncio.shield(retirement), 1)
            assert copy.is_file()
        else:
            await asyncio.wait_for(asyncio.shield(retirement), 1)
        await owner.aclose()
        assert calls == (2 if fails_late else 1) and not copy.parent.exists()
    finally:
        release.set()
        await close_remote()
