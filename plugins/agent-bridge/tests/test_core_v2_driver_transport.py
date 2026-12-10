"""Unit and real detached SessionHost end-to-end tests for core_v2.driver_transport."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2.actor import SessionEngine, SessionState
from agent_bridge.core_v2.driver_transport import (
    DriverRemoteVenueTransport,
    ForwardTunnel,
    LocalDriverVenueTransport,
    _stop_local_pid_verified,
)
from agent_bridge.core_v2.reconciler import (
    ConnectedHost,
    ReconcileOutcome,
    RegistrationReconciler,
    SessionHostTarget,
)
from agent_bridge.core_v2.transports import (
    HostRegistration,
    TransportUnavailableError,
)
from agent_bridge.session_host import far_side_client, far_side_v2

_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_PIDNS = "pid:[4026531836]"
_DIR_TOKEN = "a" * 32
_LAUNCH_ID = "0123456789abcdef0123456789abcdef"
_SECRET_HEX = "f" * 64
_ECHO = (
    "import sys\n"
    "for line in sys.stdin:\n"
    "    sys.stdout.write(line)\n"
    "    sys.stdout.flush()\n"
)
_POLICY_CONTEXT = json.dumps(
    {"schema": "agent-bridge.receiving-policy", "version": 1, "marketplaceId": ""},
    separators=(",", ":"),
)


def _sample_instance() -> dict[str, object]:
    return {
        "boot_id": _BOOT_ID,
        "pidns": _PIDNS,
        "init_start": 100,
        "dir_token": _DIR_TOKEN,
        "machine_id": "",
    }


def _sample_hint(
    *,
    session_id: str = "sess-1",
    launch_id: str = _LAUNCH_ID,
    port: int = 51234,
    host_pid: int = 4321,
    host_start_ticks: int = 9001,
) -> dict[str, object]:
    return {
        "contract": far_side_v2.REGISTRATION,
        "version": 2,
        "session_id": session_id,
        "launch_id": launch_id,
        "port": port,
        "host_pid": host_pid,
        "host_start_ticks": host_start_ticks,
        "host_sid": host_pid,
        "boot_id": _BOOT_ID,
    }


def _list_json(
    *,
    hints: list[dict[str, object]] | None = None,
    claims: list[dict[str, object]] | None = None,
) -> str:
    return json.dumps({
        "contract": far_side_v2.REGISTRATION_LIST,
        "version": 2,
        "instance": _sample_instance(),
        "hints": hints if hints is not None else [],
        "claims": claims if claims is not None else [],
    })


def _prepare_json() -> str:
    return json.dumps({
        "contract": far_side_v2.PREPARE,
        "version": 2,
        "uid": 1000,
        "instance": _sample_instance(),
        "hints": [],
        "claims": [],
        "unreadable": [],
        "complete": True,
    })


def _ready_line(
    *,
    launch_id: str = _LAUNCH_ID,
    port: int = 51234,
    host_pid: int = 4321,
    host_start_ticks: int = 9001,
) -> str:
    payload = json.dumps({
        "contract": far_side_v2.READY,
        "version": 2,
        "launch_id": launch_id,
        "boot_id": _BOOT_ID,
        "port": port,
        "host_pid": host_pid,
        "host_start_ticks": host_start_ticks,
        "host_sid": host_pid,
    })
    return f"{far_side_v2.READY_PREFIX}{payload}\n"


@dataclass
class _FakeForward:
    local_port: int = 45001
    establish_error: Exception | None = None
    cancel_errors: list[Exception] = field(default_factory=list)
    establish_calls: int = 0
    cancel_calls: int = 0

    async def establish(self) -> int:
        self.establish_calls += 1
        if self.establish_error is not None:
            raise self.establish_error
        return self.local_port

    async def cancel(self) -> None:
        self.cancel_calls += 1
        if self.cancel_errors:
            raise self.cancel_errors.pop(0)


@dataclass
class _FakeRemoteTransport:
    boundary: str = "codespace"
    running: bool | Exception = True
    remote_home: str = "/home/remote-user"
    existing_paths: set[str] = field(default_factory=set)
    run_replies: list[tuple[int, str, str] | Exception] = field(default_factory=list)
    pushed: list[tuple[str, str]] = field(default_factory=list)
    commands: list[tuple[str, bytes | None]] = field(default_factory=list)
    path_checks: list[str] = field(default_factory=list)
    running_checks: int = 0

    async def is_running(self) -> bool:
        self.running_checks += 1
        if isinstance(self.running, Exception):
            raise self.running
        return self.running

    async def home_dir(self) -> str:
        return self.remote_home

    async def path_exists(self, remote_path: str) -> bool:
        self.path_checks.append(remote_path)
        return remote_path in self.existing_paths

    async def push_file(self, local_path: str, remote_path: str) -> None:
        self.pushed.append((local_path, remote_path))
        self.existing_paths.add(remote_path)

    async def run(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        self.commands.append((command, input_bytes))
        if not self.run_replies:
            return 0, "", ""
        reply = self.run_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ssh_config(self) -> dict[str, str]:
        return {"host_alias": "remote-box"}

    def reverse_forwards(self) -> list[str]:
        return []


@dataclass
class _MeshOnlyTransport(_FakeRemoteTransport):
    """Mesh SSH shape: has no non-waking ``is_running`` API."""

    boundary: str = "ssh"
    is_running: Any = None


@pytest.mark.asyncio
async def test_stopped_codespace_is_not_woken_during_passive_reconcile(tmp_path: Path) -> None:
    fake_bundle = tmp_path / "session-host-deadbeef01234567.pyz"
    fake_bundle.write_bytes(b"bundle")
    remote = _FakeRemoteTransport(boundary="codespace", running=False)
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="codespace:cs-1",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "deadbeef" * 8),
    )

    assert venue.capabilities.allow_wake_on_reconcile is False
    reconciler = RegistrationReconciler()
    target = SessionHostTarget(session_id="sess-1", secret_hex=_SECRET_HEX, launch_id=_LAUNCH_ID)

    result = await reconciler.reconcile_once(target, venue, passive=True)
    assert result.outcome is ReconcileOutcome.SKIPPED_SLEEPING
    assert remote.running_checks == 1
    assert remote.path_checks == []
    assert remote.pushed == []
    assert remote.commands == []


@pytest.mark.asyncio
async def test_awake_check_error_maps_to_transport_unavailable(tmp_path: Path) -> None:
    fake_bundle = tmp_path / "session-host-1111222233334444.pyz"
    fake_bundle.write_bytes(b"bundle")
    remote = _FakeRemoteTransport(boundary="container", running=RuntimeError("docker socket down"))
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="container:dev-1",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "1111" * 16),
    )

    with pytest.raises(TransportUnavailableError):
        await venue.is_target_awake()


@pytest.mark.asyncio
async def test_mesh_ssh_deploys_bundle_to_user_cache_and_invalidates_on_no_reply(
    tmp_path: Path,
) -> None:
    fake_bundle = tmp_path / "session-host-abcdef0123456789.pyz"
    fake_bundle.write_bytes(b"bundle")
    remote = _MeshOnlyTransport(
        remote_home="/home/alice",
        run_replies=[
            (0, _list_json(hints=[_sample_hint()]), ""),
            (127, "", "No such file"),  # triggers no-reply + bundle cache invalidation
            (0, _list_json(hints=[]), ""),
        ],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="ssh:remote-1",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "abcdef01" * 8),
    )

    assert venue.capabilities.allow_wake_on_reconcile is True
    assert await venue.is_target_awake() is None

    regs = await venue.list_registrations("sess-1")
    expected_remote = (
        "/home/alice/.cache/agent-bridge/session-host/"
        "session-host-abcdef0123456789.pyz"
    )
    assert remote.pushed == [(str(fake_bundle), expected_remote)]
    assert len(regs) == 1
    assert regs[0].launch_id == _LAUNCH_ID
    assert regs[0].remote_port == 51234
    assert regs[0].pidns == _PIDNS

    # Simulate remote bundle vanishing: no-reply clears cached path so next call re-ships.
    remote.existing_paths.discard(expected_remote)
    with pytest.raises(TransportUnavailableError):
        await venue.list_registrations("sess-1")

    regs_after = await venue.list_registrations("sess-1")
    assert regs_after == []
    assert len(remote.pushed) == 2


@pytest.mark.asyncio
async def test_remote_launch_passes_secret_on_stdin_only_and_classifies_errors(
    tmp_path: Path,
) -> None:
    fake_bundle = tmp_path / "session-host-0000111122223333.pyz"
    fake_bundle.write_bytes(b"bundle")
    remote = _FakeRemoteTransport(
        boundary="container",
        run_replies=[
            (0, _prepare_json(), ""),
            (0, _ready_line(port=55555, host_pid=7777, host_start_ticks=12345), ""),
            # Busy launch -> TransportUnavailableError (retriable / reconcilable)
            (0, _prepare_json(), ""),
            (
                4,
                json.dumps(
                    {"contract": far_side_v2.LAUNCH_ERROR, "version": 2, "error": "busy"}
                ),
                "",
            ),
            # Policy refusal -> RuntimeError (deterministic refusal)
            (0, _prepare_json(), ""),
            (
                2,
                json.dumps(
                    {"contract": far_side_v2.LAUNCH_ERROR, "version": 2, "error": "policy-refused"}
                ),
                "",
            ),
        ],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="container:c1",
        child_argv=["copilot", "--acp", "--stdio"],
        cwd="/workspaces/app",
        policy_context=_POLICY_CONTEXT,
        bundle_builder=lambda: (fake_bundle, "0000" * 16),
    )

    reg = await venue.launch(
        session_id="sess-1",
        launch_id=_LAUNCH_ID,
        secret_hex=_SECRET_HEX,
        env={"CUSTOM_FLAG": "hello world"},
    )
    assert reg.remote_port == 55555
    assert reg.host_pid == 7777
    assert reg.host_start_ticks == 12345
    assert reg.boot_id == _BOOT_ID
    assert reg.pidns == _PIDNS

    launch_cmd, launch_stdin = remote.commands[1]
    assert _SECRET_HEX not in launch_cmd
    assert "CUSTOM_FLAG=" in launch_cmd
    assert launch_stdin == (_SECRET_HEX + "\n").encode("ascii")

    with pytest.raises(TransportUnavailableError, match="busy"):
        await venue.launch(session_id="sess-1", launch_id=_LAUNCH_ID, secret_hex=_SECRET_HEX)

    with pytest.raises(RuntimeError, match="policy-refused"):
        await venue.launch(session_id="sess-1", launch_id=_LAUNCH_ID, secret_hex=_SECRET_HEX)

    with pytest.raises(ValueError, match="invalid environment variable name"):
        await venue.launch(
            session_id="sess-1",
            launch_id=_LAUNCH_ID,
            secret_hex=_SECRET_HEX,
            env={"BAD;KEY": "1"},
        )


@pytest.mark.asyncio
async def test_forward_tunnel_and_remote_stop_host_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bundle = tmp_path / "session-host-aaaa1111bbbb2222.pyz"
    fake_bundle.write_bytes(b"bundle")
    forwards: list[_FakeForward] = []

    def factory(_config: Any, _remote_port: int) -> _FakeForward:
        fwd = _FakeForward(local_port=46000 + len(forwards))
        forwards.append(fwd)
        return fwd

    remote = _FakeRemoteTransport(
        boundary="container",
        run_replies=[
            # Fallback list_registrations when terminate reports unavailable (already gone)
            (0, _list_json(hints=[]), ""),
            # Fallback list_registrations when terminate reports unavailable (still present)
            (0, _list_json(hints=[_sample_hint()]), ""),
        ],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="container:c1",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "aaaa" * 16),
        forward_factory=factory,
    )
    venue.register_secret("sess-1", _LAUNCH_ID, _SECRET_HEX)

    reg = HostRegistration(
        session_id="sess-1",
        launch_id=_LAUNCH_ID,
        remote_port=51234,
        host_pid=4321,
        host_start_ticks=9001,
        boot_id=_BOOT_ID,
        pidns=_PIDNS,
    )

    # 1. Clean terminate returns True and closes tunnel.
    async def ok_terminate(*_args: Any, **_kwargs: Any) -> tuple[str, int]:
        return ("complete", 0)

    monkeypatch.setattr(far_side_client, "terminate", ok_terminate)
    assert await venue.stop_host(reg) is True
    assert forwards[0].cancel_calls == 1

    # 2. Unavailable terminate checks list_registrations -> absent means already stopped (True).
    venue.register_secret("sess-1", _LAUNCH_ID, _SECRET_HEX)

    async def unavailable_terminate(*_args: Any, **_kwargs: Any) -> tuple[str, int]:
        raise far_side_v2.FarSideError("unavailable")

    monkeypatch.setattr(far_side_client, "terminate", unavailable_terminate)
    assert await venue.stop_host(reg) is True
    assert forwards[1].cancel_calls == 1

    # 3. Unavailable terminate when registration still exists -> False (not confirmed stopped).
    venue.register_secret("sess-1", _LAUNCH_ID, _SECRET_HEX)
    assert await venue.stop_host(reg) is False
    assert forwards[2].cancel_calls == 1

    # 4. ForwardTunnel retries close if cancel fails once, then becomes idempotent.
    flaky = _FakeForward(cancel_errors=[RuntimeError("transient close error")])
    tunnel = ForwardTunnel(_forward=flaky, local_host="127.0.0.1", local_port=47000)
    with pytest.raises(RuntimeError):
        await tunnel.close()
    await tunnel.close()
    await tunnel.close()
    assert flaky.cancel_calls == 2


@pytest.mark.asyncio
async def test_local_pid_verified_stop_guards_against_recycled_or_unverified_pids() -> None:
    signals_sent: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        signals_sent.append((pid, sig))

    base_reg = HostRegistration(
        session_id="sess-1",
        launch_id=_LAUNCH_ID,
        remote_port=51234,
        host_pid=9999,
        host_start_ticks=5000,
        boot_id=_BOOT_ID,
    )

    # Different boot_id -> already gone, never signal.
    assert await _stop_local_pid_verified(
        base_reg,
        boot_id_reader=lambda: "22222222-2222-2222-2222-222222222222",
        ticks_reader=lambda _pid: 5000,
        kill_fn=fake_kill,
    ) is True
    assert signals_sent == []

    # Recycled PID (different start_ticks) -> original host gone, never signal.
    assert await _stop_local_pid_verified(
        base_reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_reader=lambda _pid: 7777,
        kill_fn=fake_kill,
    ) is True
    assert signals_sent == []

    # Missing host_start_ticks while PID alive -> refuse to signal, return False.
    unverified_reg = HostRegistration(
        session_id="sess-1",
        launch_id=_LAUNCH_ID,
        remote_port=51234,
        host_pid=9999,
        host_start_ticks=None,
        boot_id=_BOOT_ID,
    )
    assert await _stop_local_pid_verified(
        unverified_reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_reader=lambda _pid: 5000,
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == []

    # Exact identity match -> sends SIGTERM and succeeds once ticks disappear.
    ticks_state = [5000, None]

    def progressive_ticks(_pid: int) -> int | None:
        return ticks_state.pop(0) if ticks_state else None

    assert await _stop_local_pid_verified(
        base_reg,
        wait_s=1.0,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_reader=progressive_ticks,
        kill_fn=fake_kill,
    ) is True
    assert signals_sent == [(9999, int(signal.SIGTERM))]


# ---------------------------------------------------------------------------
# Real detached copilot-driver-core .pyz SessionHost end-to-end tests (Linux)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def real_driver_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "linux":
        pytest.skip("v2 detached SessionHost requires Linux")
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    path, _sha = build_session_host_bundle(
        dest_dir=str(tmp_path_factory.mktemp("core-v2-bundles")),
    )
    return Path(path)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_gone(pid: int, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _force_cleanup_pid(pid: int | None) -> None:
    if sys.platform != "linux" or pid is None or pid <= 1:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="v2 detached SessionHost requires Linux")
async def test_real_detached_session_host_disconnect_rediscover_reconnect_and_terminate(
    real_driver_bundle: Path,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)

    session_id = "core-v2-e2e-1"
    launch_id = far_side_v2.new_launch_id()
    secret_hex = far_side_v2.new_launch_secret()

    transport1 = LocalDriverVenueTransport(
        child_argv=[sys.executable, "-c", _ECHO],
        cwd=str(workspace),
        policy_context=_POLICY_CONTEXT,
        bundle_path=real_driver_bundle,
        base_env={"HOME": str(home)},
    )
    host_pid: int | None = None
    connected1: ConnectedHost | None = None
    connected2: ConnectedHost | None = None
    try:
        reg = await transport1.launch(
            session_id=session_id,
            launch_id=launch_id,
            secret_hex=secret_hex,
        )
        host_pid = reg.host_pid
        assert _pid_alive(host_pid)
        assert reg.host_start_ticks is not None and reg.boot_id is not None

        # Secret must never appear in /proc/<pid>/cmdline or /proc/<pid>/environ.
        secret_bytes = secret_hex.encode("ascii")
        assert secret_bytes not in Path(f"/proc/{host_pid}/cmdline").read_bytes()
        assert secret_bytes not in Path(f"/proc/{host_pid}/environ").read_bytes()

        # Live registration file discovery finds the launched SessionHost.
        listed = await transport1.list_registrations(session_id)
        assert len(listed) == 1
        assert listed[0].launch_id == launch_id
        assert listed[0].host_pid == host_pid
        assert listed[0].remote_port == reg.remote_port

        # First attach via RegistrationReconciler + real attach_driver_v2.
        reconciler1 = RegistrationReconciler()
        target1 = SessionHostTarget(
            session_id=session_id,
            secret_hex=secret_hex,
            launch_id=launch_id,
            last_acked=0,
        )
        rec1 = await reconciler1.reconcile_once(target1, transport1)
        assert rec1.outcome is ReconcileOutcome.RECONNECTED
        assert rec1.connected is not None
        connected1 = rec1.connected

        client1 = connected1.attachment.client
        frames1 = client1.frames()

        # Frame 1: write, receive, and ACK.
        await client1.write(b'{"msg":1}\n')
        seq1, data1 = await asyncio.wait_for(frames1.__anext__(), timeout=5.0)
        assert data1 == b'{"msg":1}\n'
        await client1.ack(seq1)

        # Frame 2: write and receive, but DO NOT ACK before disconnect.
        await client1.write(b'{"msg":2}\n')
        seq2, data2 = await asyncio.wait_for(frames1.__anext__(), timeout=5.0)
        assert seq2 > seq1
        assert data2 == b'{"msg":2}\n'

        # Simulate hard disconnect + full bridge restart (brand-new transport & reconciler).
        await connected1.close()
        connected1 = None
        assert _pid_alive(host_pid)

        transport2 = LocalDriverVenueTransport(
            child_argv=[sys.executable, "-c", _ECHO],
            cwd=str(workspace),
            policy_context=_POLICY_CONTEXT,
            bundle_path=real_driver_bundle,
            base_env={"HOME": str(home)},
        )
        reconciler2 = RegistrationReconciler()
        target2 = SessionHostTarget(
            session_id=session_id,
            secret_hex=secret_hex,
            launch_id=launch_id,
            last_acked=seq1,
        )
        rec2 = await reconciler2.reconcile_once(target2, transport2)
        assert rec2.outcome is ReconcileOutcome.RECONNECTED
        assert rec2.connected is not None
        connected2 = rec2.connected
        assert connected2.registration.host_pid == host_pid

        # Frame 2 must replay from last_acked=seq1 (without replaying frame 1).
        client2 = connected2.attachment.client
        frames2 = client2.frames()
        replayed_seq, replayed_data = await asyncio.wait_for(frames2.__anext__(), timeout=5.0)
        assert replayed_seq == seq2
        assert replayed_data == b'{"msg":2}\n'
        await client2.ack(replayed_seq)

        # New traffic after reconnect continues cleanly on the same detached Host.
        await client2.write(b'{"msg":3}\n')
        seq3, data3 = await asyncio.wait_for(frames2.__anext__(), timeout=5.0)
        assert seq3 > seq2
        assert data3 == b'{"msg":3}\n'
        await client2.ack(seq3)

        await connected2.close()
        connected2 = None

        # Clean authenticated terminate drains Host + child and removes registration files.
        transport2.register_secret(session_id, launch_id, secret_hex)
        assert await transport2.stop_host(reg) is True
        assert _wait_pid_gone(host_pid)
        assert await transport2.list_registrations(session_id) == []
        # Idempotent second stop.
        assert await transport2.stop_host(reg) is True
    finally:
        if connected1 is not None:
            with contextlib.suppress(Exception):
                await connected1.close()
        if connected2 is not None:
            with contextlib.suppress(Exception):
                await connected2.close()
        _force_cleanup_pid(host_pid)


class _EchoSessionDriver:
    """Thin SessionDriver adapter over a real SessionHostClient echo stream."""

    def __init__(self, connected: ConnectedHost) -> None:
        self._connected = connected
        self._client = connected.attachment.client
        self._frames = self._client.frames()
        self._last_acked = 0

    @property
    def last_acked(self) -> int:
        return self._last_acked

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        payload = json.dumps({"prompt": prompt, "dedup_key": dedup_key}).encode("utf-8") + b"\n"
        await self._client.write(payload)
        seq, raw = await asyncio.wait_for(self._frames.__anext__(), timeout=5.0)
        await self._client.ack(seq)
        self._last_acked = seq
        decoded = json.loads(raw.decode("utf-8"))
        return {"seq": seq, "echo": decoded["prompt"]}

    async def interrupt(self) -> None:
        return None

    async def close(self) -> None:
        await self._connected.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="v2 detached SessionHost requires Linux")
async def test_real_session_engine_survives_disconnect_and_reattaches_live_driver(
    real_driver_bundle: Path,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)

    secret_hex = far_side_v2.new_launch_secret()
    transport = LocalDriverVenueTransport(
        child_argv=[sys.executable, "-c", _ECHO],
        cwd=str(workspace),
        policy_context=_POLICY_CONTEXT,
        bundle_path=real_driver_bundle,
        base_env={"HOME": str(home)},
    )
    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(),
        driver_factory=lambda connected: _EchoSessionDriver(connected),
    )
    host_pid: int | None = None
    try:
        actor = engine.register_session(
            session_id="sess-engine-e2e",
            transport=transport,
            secret_hex=secret_hex,
            reconnect_initial_backoff_s=0.05,
            reconnect_max_backoff_s=0.2,
        )
        start_snap = await actor.ensure(dedup_key="start-1")
        assert start_snap.state is SessionState.IDLE
        assert start_snap.launch_id is not None
        regs_before = await transport.list_registrations("sess-engine-e2e")
        assert len(regs_before) == 1
        assert regs_before[0].launch_id == start_snap.launch_id
        host_pid = regs_before[0].host_pid
        assert _pid_alive(host_pid)

        out1 = await actor.submit("hello-1", dedup_key="p-1")
        assert out1["echo"] == "hello-1"

        # Simulate SSH/socket disconnect without touching the detached SessionHost.
        await actor.on_disconnect("simulated-transport-drop")
        assert _pid_alive(host_pid)

        # Next prompt transparently waits/reattaches to the SAME detached SessionHost.
        out2 = await actor.submit("hello-2", dedup_key="p-2")
        assert out2["echo"] == "hello-2"
        regs_after = await transport.list_registrations("sess-engine-e2e")
        assert len(regs_after) == 1
        assert regs_after[0].host_pid == host_pid
        assert actor.snapshot().launch_id == start_snap.launch_id
        assert actor.snapshot().state is SessionState.IDLE

        # Idempotent stop drains the real SessionHost and cleans up registrations.
        stop1 = await actor.stop(dedup_key="stop-1")
        assert stop1.state is SessionState.STOPPED
        assert _wait_pid_gone(host_pid)
        assert await transport.list_registrations("sess-engine-e2e") == []
        stop2 = await actor.stop(dedup_key="stop-1")
        assert stop2.state is SessionState.STOPPED
    finally:
        await engine.shutdown()
        _force_cleanup_pid(host_pid)
