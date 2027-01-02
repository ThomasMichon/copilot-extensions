"""Unit and real detached SessionHost end-to-end tests for core_v2.driver_transport."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_bridge.core_v2.actor import SessionEngine, SessionState
from agent_bridge.core_v2.driver_transport import (
    DriverRemoteVenueTransport,
    ForwardTunnel,
    _build_verified_local_bundle,
    _default_bundle_builder,
)
from agent_bridge.core_v2.local_driver_transport import (
    LocalDriverVenueTransport,
    _filter_live_local_registrations,
    _probe_proc_start_ticks,
    _ProcTicksState,
    _read_local_boot_id,
    _read_proc_start_ticks,
    _stop_local_pid_verified,
)
from agent_bridge.core_v2.reconciler import (
    ConnectedHost,
    ReconcileOutcome,
    RegistrationReconciler,
    SessionHostTarget,
)
from agent_bridge.core_v2.transports import (
    REMOTE_PID_OBSERVER,
    HostRegistration,
    TransportUnavailableError,
)
from agent_bridge.session_host import far_side_client, far_side_v2

_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_OLD_BOOT_ID = "22222222-2222-2222-2222-222222222222"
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


def _sample_instance(*, boot_id: str | None = _BOOT_ID) -> dict[str, object]:
    return {
        "boot_id": boot_id,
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
    boot_id: str = _BOOT_ID,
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
        "boot_id": boot_id,
    }


def _list_json(
    *,
    hints: list[dict[str, object]] | None = None,
    claims: list[dict[str, object]] | None = None,
    instance_boot_id: str | None = _BOOT_ID,
) -> str:
    return json.dumps({
        "contract": far_side_v2.REGISTRATION_LIST,
        "version": 2,
        "instance": _sample_instance(boot_id=instance_boot_id),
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
    cancel_errors: list[BaseException] = field(default_factory=list)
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
    verify_verdicts: list[str] = field(default_factory=list)
    pid_verdicts: list[list[str]] = field(default_factory=list)
    reverse_specs: list[str] = field(default_factory=list)
    prepare_ok: bool = True
    promote_ok: bool = True
    run_replies: list[tuple[int, str, str] | Exception] = field(default_factory=list)
    pushed: list[tuple[str, str]] = field(default_factory=list)
    commands: list[tuple[str, bytes | None]] = field(default_factory=list)
    verify_calls: int = 0
    promote_calls: int = 0
    running_checks: int = 0

    async def is_running(self) -> bool:
        self.running_checks += 1
        if isinstance(self.running, Exception):
            raise self.running
        return self.running

    async def home_dir(self) -> str:
        return self.remote_home

    async def path_exists(self, _remote_path: str) -> bool:
        return False

    async def push_file(self, local_path: str, remote_path: str) -> None:
        self.pushed.append((local_path, remote_path))

    async def run(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        self.commands.append((command, input_bytes))
        if "DIR_UNSAFE" in command and "MATCH" in command:
            self.verify_calls += 1
            verdict = self.verify_verdicts.pop(0) if self.verify_verdicts else "MISSING"
            return 0, f"{verdict}\n", ""
        if "os.makedirs" in command and "os.fchmod" in command:
            return (0, "OK\n", "") if self.prepare_ok else (2, "", "unsafe dir")
        if "os.replace" in command and "INSTALLED" in command:
            self.promote_calls += 1
            return (0, "INSTALLED\n", "") if self.promote_ok else (3, "", "digest mismatch")
        if "/proc/self" in command and "DEAD" in command and "ALIVE" in command:
            if self.pid_verdicts:
                verdicts = self.pid_verdicts.pop(0)
            else:
                verdicts = ["ALIVE"] * max(1, command.count(":"))
            return 0, "\n".join(verdicts) + "\n", ""
        if not self.run_replies:
            return 0, "", ""
        reply = self.run_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ssh_config(self) -> dict[str, str]:
        return {"host_alias": "remote-box"}

    def reverse_forwards(self) -> list[str]:
        return list(self.reverse_specs)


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
async def test_remote_bundle_uses_private_user_cache_verifies_digest_and_replaces_corrupt(
    tmp_path: Path,
) -> None:
    fake_bundle = tmp_path / "session-host-abcdef0123456789.pyz"
    fake_bundle.write_bytes(b"bundle-v2-bytes")

    # 1. DIR_UNSAFE fails closed without pushing or running the bundle.
    unsafe_remote = _FakeRemoteTransport(
        boundary="container",
        remote_home="/home/alice",
        verify_verdicts=["DIR_UNSAFE"],
    )
    unsafe_venue = DriverRemoteVenueTransport(
        unsafe_remote,
        venue_id="container:c-unsafe",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "abcdef01" * 8),
    )
    with pytest.raises(TransportUnavailableError, match="ownership/permission"):
        await unsafe_venue.list_registrations("sess-1")
    assert unsafe_remote.pushed == []

    # 2. MISMATCH replaces corrupt bundle atomically via temp file + promote,
    #    and no-reply clears cache so a subsequent MISMATCH re-replaces it.
    remote = _MeshOnlyTransport(
        remote_home="/home/alice",
        verify_verdicts=["MISMATCH", "MISMATCH"],
        run_replies=[
            (0, _list_json(hints=[_sample_hint()]), ""),
            (127, "", "corrupted bundle"),  # triggers no-reply + cache invalidation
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
    assert len(regs) == 1
    assert regs[0].launch_id == _LAUNCH_ID
    assert regs[0].pidns == _PIDNS
    assert remote.verify_calls == 1
    assert remote.promote_calls == 1
    assert len(remote.pushed) == 1
    assert remote.pushed[0][1].startswith(
        "/home/alice/.cache/agent-bridge/session-host/.tmp-session-host-abcdef0123456789.pyz-"
    )

    with pytest.raises(TransportUnavailableError):
        await venue.list_registrations("sess-1")

    regs_after = await venue.list_registrations("sess-1")
    assert regs_after == []
    assert remote.verify_calls == 2
    assert remote.promote_calls == 2
    assert len(remote.pushed) == 2


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="POSIX mode/O_NOFOLLOW bundle checks")
async def test_remote_bundle_scripts_execute_against_real_filesystem(tmp_path: Path) -> None:
    """Run the actual verify/prepare/promote scripts against a real local directory."""
    import shutil

    src_bundle = tmp_path / "src" / "session-host-1234567890abcdef.pyz"
    src_bundle.parent.mkdir()
    src_bundle.write_bytes(b"real-pyz-payload-bytes")
    remote_home = tmp_path / "remote-home"
    remote_home.mkdir(mode=0o700)

    class _RealLocalExecRemote:
        boundary = "ssh"

        def __init__(self) -> None:
            self.pushes = 0

        async def home_dir(self) -> str:
            return str(remote_home)

        async def push_file(self, local_path: str, remote_path: str) -> None:
            self.pushes += 1
            shutil.copyfile(local_path, remote_path)

        async def run(
            self, command: str, *, timeout: float = 30.0, input_bytes: bytes | None = None,
        ) -> tuple[int, str, str]:
            stdin_pipe = (
                asyncio.subprocess.PIPE
                if input_bytes is not None
                else asyncio.subprocess.DEVNULL
            )
            proc = await asyncio.create_subprocess_exec(
                "sh", "-c", command,
                stdin=stdin_pipe,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(input_bytes), timeout=timeout)
            return int(proc.returncode or 0), out.decode(), err.decode()

        def ssh_config(self) -> dict[str, str]:
            return {"host_alias": "local-test"}

    remote = _RealLocalExecRemote()
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="ssh:real-fs",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (src_bundle, "1234" * 16),
    )

    # First ensure: missing -> prepares 0700 dir, uploads temp, promotes with 0600.
    installed = Path(await venue._ensure_bundle())
    assert installed.read_bytes() == b"real-pyz-payload-bytes"
    assert (installed.stat().st_mode & 0o777) == 0o600
    assert (installed.parent.stat().st_mode & 0o777) == 0o700
    assert remote.pushes == 1

    # Fresh transport against same intact file -> verified MATCH, zero pushes.
    venue2 = DriverRemoteVenueTransport(
        remote,
        venue_id="ssh:real-fs",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (src_bundle, "1234" * 16),
    )
    assert Path(await venue2._ensure_bundle()) == installed
    assert remote.pushes == 1

    # Corrupt the cached bundle bytes -> fresh transport detects MISMATCH and replaces atomically.
    installed.write_bytes(b"corrupted-payload-byte")
    venue3 = DriverRemoteVenueTransport(
        remote,
        venue_id="ssh:real-fs",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (src_bundle, "1234" * 16),
    )
    assert Path(await venue3._ensure_bundle()) == installed
    assert installed.read_bytes() == b"real-pyz-payload-bytes"
    assert remote.pushes == 2

    # Group-accessible cache dir -> DIR_UNSAFE fails closed without pushing.
    os.chmod(installed.parent, 0o750)  # noqa: S103 -- intentionally testing unsafe-mode rejection
    venue4 = DriverRemoteVenueTransport(
        remote,
        venue_id="ssh:real-fs",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (src_bundle, "1234" * 16),
    )
    with pytest.raises(TransportUnavailableError, match="ownership/permission"):
        await venue4._ensure_bundle()
    assert remote.pushes == 2


@pytest.mark.asyncio
async def test_list_registrations_filters_previous_boot_hints_remote_and_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bundle = tmp_path / "session-host-bbbb1111cccc2222.pyz"
    fake_bundle.write_bytes(b"bundle")

    stale_hint = _sample_hint(launch_id="b" * 32, boot_id=_OLD_BOOT_ID, port=50001)
    live_hint = _sample_hint(launch_id=_LAUNCH_ID, boot_id=_BOOT_ID, port=50002)
    remote = _FakeRemoteTransport(
        boundary="container",
        verify_verdicts=["MATCH"],
        run_replies=[
            (0, _list_json(hints=[stale_hint], instance_boot_id=_BOOT_ID), ""),
            (0, _list_json(hints=[stale_hint, live_hint], instance_boot_id=_BOOT_ID), ""),
        ],
    )
    remote_venue = DriverRemoteVenueTransport(
        remote,
        venue_id="container:reboot-1",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "bbbb" * 16),
    )

    reconciler = RegistrationReconciler()
    target = SessionHostTarget(session_id="sess-1", secret_hex=_SECRET_HEX)
    rec = await reconciler.reconcile_once(target, remote_venue, passive=False)
    assert rec.outcome is ReconcileOutcome.ABSENT

    regs = await remote_venue.list_registrations("sess-1")
    assert [r.launch_id for r in regs] == [_LAUNCH_ID]

    local_venue = LocalDriverVenueTransport(
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_path=fake_bundle,
    )

    async def fake_run_bundle(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
        return 0, _list_json(hints=[stale_hint, live_hint], instance_boot_id=_BOOT_ID), ""

    from agent_bridge.core_v2 import local_driver_transport

    monkeypatch.setattr(local_venue, "_run_bundle", fake_run_bundle)
    monkeypatch.setattr(
        local_driver_transport,
        "_probe_proc_start_ticks",
        lambda _pid: (_ProcTicksState.PRESENT, 9001),
    )
    local_regs = await local_venue.list_registrations("sess-1")
    assert [r.launch_id for r in local_regs] == [_LAUNCH_ID]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="requires the local procfs observer")
@pytest.mark.parametrize("namespace_present", [True, False])
async def test_strict_listing_never_filters_live_hints_using_a_different_namespace(
    monkeypatch: pytest.MonkeyPatch, namespace_present: bool,
) -> None:
    boot = _read_local_boot_id()
    ticks = _read_proc_start_ticks(os.getpid())
    assert boot is not None and ticks is not None
    own_namespace = os.readlink("/proc/self/ns/pid")
    other_namespace = "pid:[1]" if own_namespace != "pid:[1]" else "pid:[2]"
    hint = _sample_hint(launch_id=_LAUNCH_ID, boot_id=boot, host_pid=os.getpid(), host_start_ticks=ticks + 1)
    reply = json.loads(_list_json(hints=[hint], instance_boot_id=boot))
    reply["instance"]["pidns"] = other_namespace if namespace_present else None
    venue = DriverRemoteVenueTransport(_FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"])
    inspected = False

    async def bundle(*, read_only: bool = False) -> str:
        assert read_only
        return "fixture.pyz"

    async def run(command: str, *, timeout: float) -> tuple[int, str, str]:
        nonlocal inspected
        args = shlex.split(command)
        if "--list-registrations" in args:
            assert "--require-complete" in args
            return 0, json.dumps(reply), ""
        inspected = True
        proc = await asyncio.create_subprocess_exec(
            sys.executable, *args[1:], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        assert proc.returncode is not None
        return proc.returncode, out.decode(), err.decode()

    monkeypatch.setattr(venue, "_ensure_bundle", bundle)
    monkeypatch.setattr(venue, "_run_remote", run)
    if namespace_present:
        regs = await venue.list_registrations_for_end("sess-1")
        assert [reg.launch_id for reg in regs] == [_LAUNCH_ID] and not inspected
        assert not await venue.confirm_end_absence("sess-1", regs[0])
        assert inspected
    else:
        with pytest.raises(TransportUnavailableError, match="instance-unreadable"):
            await venue.list_registrations_for_end("sess-1")
        assert not inspected


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="requires the local procfs observer")
@pytest.mark.parametrize(("boot", "confirmed"), [
    ("11111111-2222-4333-8444-555555555555", True),
    (None, False),
    ("unknown", False),
    (_BOOT_ID, False),
])
async def test_exact_local_end_absence_requires_verified_reboot_or_same_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, boot: str | None, confirmed: bool,
) -> None:
    from agent_bridge.core_v2 import local_driver_transport

    reg = HostRegistration(
        "reboot-test", _LAUNCH_ID, 43001, 4111,
        host_start_ticks=200, boot_id=_BOOT_ID, pidns="pid:[1]",
    )
    transport = LocalDriverVenueTransport(child_argv=["copilot"], bundle_path=tmp_path / "fake.pyz")
    monkeypatch.setattr(local_driver_transport, "_read_local_boot_id", lambda: boot)
    monkeypatch.setattr(local_driver_transport, "os", SimpleNamespace(readlink=lambda _path: "pid:[2]"))
    assert await transport.confirm_end_absence(reg.session_id, reg) is confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("already_absent", [False, True])
async def test_windows_remote_exact_end_requires_a_recoverable_whole_job(
    monkeypatch: pytest.MonkeyPatch, already_absent: bool,
) -> None:
    from agent_bridge.core_v2 import driver_transport

    transport = DriverRemoteVenueTransport(
        _FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"],
    )
    reg = HostRegistration(
        "windows-job", _LAUNCH_ID, 43001, 4111,
        host_start_ticks=200, boot_id=_BOOT_ID, pidns="pid:[1]",
    )
    transport.register_secret(reg.session_id, reg.launch_id, "fixture-secret")
    monkeypatch.setattr(driver_transport, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(transport, "confirm_end_absence", AsyncMock(return_value=already_absent))
    monkeypatch.setattr(transport, "list_registrations_for_end", AsyncMock(return_value=[]))
    open_forward = AsyncMock(side_effect=AssertionError("must not open an unprovable Job"))
    monkeypatch.setattr(transport, "_open_forward", open_forward)
    dispatch = AsyncMock()
    if already_absent:
        assert await transport.stop_exact_host(reg, before_dispatch=dispatch)
    else:
        with pytest.raises(TransportUnavailableError, match="stop-forward-custody-unsupported"):
            await transport.stop_exact_host(reg, before_dispatch=dispatch)
    open_forward.assert_not_awaited()
    dispatch.assert_not_awaited()
    await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="requires the local procfs observer")
@pytest.mark.parametrize(("pinned", "claim", "confirmed"), [
    (True, False, True), (True, True, False), (False, False, False),
])
async def test_verified_remote_reboot_requires_pinned_venue_and_strict_empty_census(
    monkeypatch: pytest.MonkeyPatch, pinned: bool, claim: bool, confirmed: bool,
) -> None:
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    current_boot = _read_local_boot_id()
    assert current_boot is not None and current_boot != _BOOT_ID
    reg = HostRegistration(
        "remote-reboot", _LAUNCH_ID, 43001, os.getpid(),
        host_start_ticks=200, boot_id=_BOOT_ID, pidns="pid:[1]",
    )
    profile = GeneratedHostProfile(
        "fixture", "a" * 64,
        b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
    )
    mesh = MeshSshTransport(
        "fixture", generated=profile if pinned else None,
        generated_identity=("/fixture", "a" * 32) if pinned else None,
    )
    transport = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    hints = [_sample_hint(session_id=reg.session_id, launch_id=_LAUNCH_ID, boot_id=current_boot)] if claim else []
    list_reply = _list_json(hints=hints, instance_boot_id=current_boot)
    censuses = 0

    async def run(command: str, *, timeout: float) -> tuple[int, str, str]:
        nonlocal censuses
        args = shlex.split(command)
        if "--list-registrations" in args:
            assert "--require-complete" in args
            censuses += 1
            return 0, list_reply, ""
        proc = await asyncio.create_subprocess_exec(
            sys.executable, *args[1:], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        assert proc.returncode is not None
        return proc.returncode, out.decode(), err.decode()

    async def cached_observer(*, read_only: bool = False) -> str:
        assert read_only
        return "fixture.pyz"

    monkeypatch.setattr(transport, "_ensure_bundle", cached_observer)
    monkeypatch.setattr(transport, "_run_remote", run)
    try:
        if confirmed:
            dispatch = AsyncMock(side_effect=AssertionError("confirmed absence must not signal"))
            assert await transport.stop_exact_host(reg, before_dispatch=dispatch)
            dispatch.assert_not_awaited()
            assert censuses == 1
        else:
            assert not await transport.confirm_end_absence(reg.session_id, reg)
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_exact_discovery_refuses_an_unpinned_ssh_alias_before_using_remote_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    mesh = MeshSshTransport("fixture")
    venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    remote = AsyncMock(side_effect=AssertionError("must not query unpinned SSH alias"))
    monkeypatch.setattr(venue, "_run_remote", remote)
    try:
        with pytest.raises(TransportUnavailableError, match="original-venue-unverified"):
            await venue.list_registrations_for_end("original-venue")
        remote.assert_not_awaited()
    finally:
        await venue.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("permanent_close", [False, True])
async def test_mesh_end_drain_joins_unwinding_command_and_can_roll_back(permanent_close: bool) -> None:
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.core_v2.mesh_profile import drain_venue_mesh_commands
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    profile = GeneratedHostProfile(
        "fixture", "a" * 64,
        b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
    )
    mesh = MeshSshTransport("fixture", generated=profile, generated_identity=("/fixture", "a" * 32))
    venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    unwinding, finish = asyncio.Event(), asyncio.Event()
    filename = mesh.ssh_config().config_file
    assert filename is not None
    path = Path(filename)

    async def command() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            unwinding.set()
            await finish.wait()
            raise

    try:
        with pytest.raises(TimeoutError):
            await mesh._cleanup.within(command(), .02)
        await asyncio.wait_for(unwinding.wait(), 1)
        with pytest.raises(TransportUnavailableError, match="hosted-ssh-cleanup-pending"):
            async with drain_venue_mesh_commands(venue, timeout=.02):
                pytest.fail("placement release must not run while SSH cleanup is pending")
        assert path.is_file()
        if permanent_close:
            closing = asyncio.create_task(mesh.aclose(timeout=1))
            await asyncio.sleep(0)
            assert not closing.done()
            finish.set()
            assert await closing and not path.exists()
            return
        finish.set()

        with pytest.raises(RuntimeError, match="fixture deletion failed"):
            async with drain_venue_mesh_commands(venue, timeout=1):
                raise RuntimeError("fixture deletion failed")
        assert not path.exists()
        restored_name = mesh.ssh_config().config_file
        assert restored_name is not None
        restored = Path(restored_name)
        assert restored.read_bytes() == profile.data
        assert await mesh._cleanup.within(asyncio.sleep(0, result=True), 1)

        async with drain_venue_mesh_commands(venue, timeout=1) as commit:
            assert commit is not None
            assert not restored.exists()
            commit()
    finally:
        finish.set()
        await venue.aclose()


@pytest.mark.asyncio
async def test_mesh_profile_remains_until_owned_ssh_child_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    from ssh_manager import manager as ssh_manager_module
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.core_v2.mesh_profile import drain_venue_mesh_commands
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    profile = GeneratedHostProfile(
        "fixture", "a" * 64, b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
    )
    mesh = MeshSshTransport("fixture", generated=profile, generated_identity=("/fixture", "a" * 32))
    venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    config = mesh.ssh_config().config_file
    assert config is not None
    filename = Path(config)
    owner = await mesh._manager.ensure_connected(mesh._key, mesh._source, [])
    child = SimpleNamespace(returncode=None)
    owner.child_processes.append(cast(Any, child))
    attempts = 0

    async def terminate(proc: Any, **_kwargs: Any) -> None:
        nonlocal attempts
        assert proc is child and filename.is_file()
        attempts += 1
        if attempts == 2:
            proc.returncode = 0

    monkeypatch.setattr(ssh_manager_module, "_terminate_process_tree", terminate)
    try:
        with pytest.raises(TransportUnavailableError, match="ssh-profile-cleanup-unconfirmed"):
            async with drain_venue_mesh_commands(venue, timeout=1):
                pytest.fail("profile retirement advanced with a live SSH child")
        assert filename.is_file() and child in owner.child_processes
        with pytest.raises(RuntimeError):
            await mesh._manager.ensure_connected(mesh._key, mesh._source, [])
        async with drain_venue_mesh_commands(venue, timeout=1) as commit:
            assert not filename.exists() and attempts == 2
            assert commit is not None
            commit()
    finally:
        child.returncode = 0
        await venue.aclose()


@pytest.mark.asyncio
async def test_mesh_profile_close_refusal_is_retryable_without_changing_original_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.core_v2.mesh_profile import drain_venue_mesh_commands
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    profile = GeneratedHostProfile(
        "fixture", "a" * 64,
        b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
    )
    mesh = MeshSshTransport("fixture", generated=profile, generated_identity=("/fixture", "a" * 32))
    venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    original = mesh._generated
    assert original is not None
    filename = mesh.ssh_config().config_file
    assert filename is not None
    old_path = Path(filename)
    cached = await mesh._manager.ensure_connected(mesh._key, mesh._source, [])
    assert cached.config.config_file == str(old_path)
    close = original.close
    attempts = 0

    def close_once_refused() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("fixture: private profile still held")
        close()

    monkeypatch.setattr(original, "close", close_once_refused)
    try:
        with pytest.raises(TransportUnavailableError, match="ssh-profile-cleanup-unconfirmed"):
            async with drain_venue_mesh_commands(venue, timeout=1):
                pytest.fail("placement release must wait for profile cleanup")
        assert old_path.is_file()
        active = mesh.ssh_config().config_file
        assert active is not None and Path(active).read_bytes() == profile.data
        assert Path(active) != old_path and mesh._retained_profile_cleanup == [original]
        retry = await mesh._manager.ensure_connected(mesh._key, mesh._source, [])
        assert retry.config.config_file == active and retry is not cached
        async with drain_venue_mesh_commands(venue, timeout=1) as commit:
            assert commit is not None
            assert not old_path.exists() and not Path(active).exists() and attempts == 2
            commit()
    finally:
        await venue.aclose()


@pytest.mark.asyncio
async def test_windows_builder_keeps_unpinned_retained_mesh_rows_read_only_for_exact_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import transport_builder
    from agent_bridge.transport import SpawnTarget

    target = SpawnTarget(type="ssh", host="fixture", cwd="/fixture")
    for platform in ("win32", "darwin"):
        assert not transport_builder.supports_core_v2_target(target, platform=platform)
        assert transport_builder.supports_core_v2_target(target, platform=platform, retained_ssh=True)
    monkeypatch.setattr(transport_builder, "os", SimpleNamespace(name="nt", getcwd=os.getcwd))
    monkeypatch.setattr(transport_builder, "sys", SimpleNamespace(platform="win32"))
    venue = transport_builder.build_venue_transport(
        "retained-windows", {"target": {"type": target.type, "host": target.host, "cwd": target.cwd}},
    )
    assert isinstance(venue, DriverRemoteVenueTransport)
    remote = AsyncMock(side_effect=AssertionError("must not query unpinned SSH alias"))
    monkeypatch.setattr(venue._transport, "run", remote)
    try:
        with pytest.raises(TransportUnavailableError, match="original-venue-unverified"):
            await venue.list_registrations_for_end("retained-windows")
        with pytest.raises(TransportUnavailableError, match="original-venue-unverified"):
            await venue.launch(
                session_id="retained-windows", launch_id=_LAUNCH_ID, secret_hex=_SECRET_HEX,
            )
        remote.assert_not_awaited()
    finally:
        await venue.aclose()


@pytest.mark.asyncio
async def test_strict_end_discovery_does_not_install_a_missing_remote_observer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tmp_path / "observer.pyz"
    bundle.write_bytes(b"fixture")
    venue = DriverRemoteVenueTransport(
        _FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"],
        bundle_builder=lambda: (bundle, "unused"),
    )
    monkeypatch.setattr(venue, "_resolve_remote_dir", AsyncMock(return_value="/fixture/cache"))
    monkeypatch.setattr(venue, "_verify_remote_bundle", AsyncMock(return_value="MISSING"))
    install = AsyncMock(side_effect=AssertionError("must not stage during a read-only end"))
    monkeypatch.setattr(venue, "_install_remote_bundle", install)
    try:
        with pytest.raises(TransportUnavailableError, match="preprovisioned-remote-observer-unavailable"):
            await venue.list_registrations_for_end("cache-miss")
        install.assert_not_awaited()
    finally:
        await venue.aclose()


@pytest.mark.asyncio
async def test_local_launch_withdraws_a_revoked_permit_before_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.transports import LaunchInputPermit, LaunchNotStarted

    transport = LocalDriverVenueTransport(child_argv=["copilot"], bundle_path=tmp_path / "unused.pyz")
    monkeypatch.setattr(transport, "_ensure_bundle", AsyncMock(return_value=tmp_path / "unused.pyz"))
    pipe = SimpleNamespace(write=Mock(), close=Mock(), is_closing=lambda: False)
    launcher = SimpleNamespace(stdin=pipe, returncode=None, kill=Mock(), wait=AsyncMock(), communicate=AsyncMock())
    prepare = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(_prepare_json().encode(), b"")))

    async def spawn(*argv: str, **_kwargs: Any) -> Any:
        return prepare if "--prepare-launch" in argv else launcher

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    withdraw = AsyncMock()
    admit = AsyncMock(return_value=LaunchInputPermit(lambda: False, withdraw))
    with pytest.raises(LaunchNotStarted, match="launch admission was withdrawn"):
        await transport.launch(session_id="sess-1", launch_id=_LAUNCH_ID, secret_hex=_SECRET_HEX, before_dispatch=admit)
    admit.assert_awaited_once()
    withdraw.assert_awaited_once()
    pipe.write.assert_not_called()
    launcher.communicate.assert_not_awaited()
    launcher.kill.assert_called_once()
    assert transport._lookup_secret("sess-1", _LAUNCH_ID) is None


@pytest.mark.asyncio
async def test_exact_local_stop_never_signals_after_an_unconfirmed_authenticated_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import local_driver_transport

    reg = HostRegistration("sess-1", _LAUNCH_ID, 50007, 4001, 9001, _BOOT_ID, _PIDNS)
    venue = LocalDriverVenueTransport(child_argv=["copilot"], bundle_path=tmp_path / "unused.pyz")
    venue.register_secret(reg.session_id, reg.launch_id, _SECRET_HEX)
    dispatched = 0

    async def before_dispatch(_deadline: float | None = None) -> None:
        nonlocal dispatched
        dispatched += 1

    async def lost_reply(*_args: Any, **kwargs: Any) -> bool:
        await kwargs["before_dispatch"]()
        raise far_side_v2.FarSideError("unavailable")

    async def unexpected_signal(*_args: Any, **_kwargs: Any) -> bool:
        pytest.fail("an unconfirmed exact protocol stop must not fall back to a signal")

    monkeypatch.setattr(venue, "confirm_end_absence", lambda *_: asyncio.sleep(0, result=False))
    monkeypatch.setattr(local_driver_transport, "_terminate_via_protocol", lost_reply)
    monkeypatch.setattr(local_driver_transport, "_stop_local_pid_verified", unexpected_signal)
    assert not await venue.stop_exact_host(reg, before_dispatch=before_dispatch)
    assert dispatched == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_exact_stop_cannot_use_pid_absence_while_registrar_still_lists_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: bool,
) -> None:
    reg = HostRegistration("sess-1", _LAUNCH_ID, 50007, 4001, 9001, _BOOT_ID, _PIDNS)

    async def retained_registration(_sid: str) -> list[HostRegistration]:
        return [reg]

    async def no_dispatch(_deadline: float | None = None) -> None:
        pytest.fail("the fixture must not dispatch")

    venue: DriverRemoteVenueTransport | LocalDriverVenueTransport
    if remote:
        venue = DriverRemoteVenueTransport(_FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"])
        monkeypatch.setattr(venue, "_filter_live_remote_registrations", lambda *_a, **_kw: asyncio.sleep(0, result=[]))
    else:
        venue = LocalDriverVenueTransport(child_argv=["copilot"], bundle_path=tmp_path / "unused.pyz")
        monkeypatch.setattr(venue, "confirm_end_absence", lambda *_: asyncio.sleep(0, result=True))
    monkeypatch.setattr(venue, "list_registrations_for_end", retained_registration)
    assert not await venue.stop_exact_host(reg, before_dispatch=no_dispatch)


@pytest.mark.asyncio
async def test_same_boot_dead_and_reused_pids_filtered_remote_and_local(
    tmp_path: Path,
) -> None:
    fake_bundle = tmp_path / "session-host-cccc1111dddd2222.pyz"
    fake_bundle.write_bytes(b"bundle")
    dead_hint = _sample_hint(launch_id="b" * 32, host_pid=4001, host_start_ticks=100, port=50101)
    unknown_hint = _sample_hint(
        launch_id="c" * 32, host_pid=4002, host_start_ticks=200, port=50102
    )
    live_hint = _sample_hint(launch_id=_LAUNCH_ID, host_pid=4003, host_start_ticks=300, port=50103)

    remote = _FakeRemoteTransport(
        boundary="container",
        verify_verdicts=["MATCH"],
        pid_verdicts=[
            ["DEAD"],
            ["DEAD", "UNKNOWN", "ALIVE"],
            ["DEAD"],
        ],
        run_replies=[
            (0, _list_json(hints=[dead_hint]), ""),
            (0, _list_json(hints=[dead_hint, unknown_hint, live_hint]), ""),
            (0, _list_json(hints=[dead_hint]), ""),
        ],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="container:crash-1",
        child_argv=["copilot", "--acp", "--stdio"],
        bundle_builder=lambda: (fake_bundle, "cccc" * 16),
    )

    # 1. Crashed Host in same boot -> filtered out -> reconciler sees ABSENT (can relaunch).
    reconciler = RegistrationReconciler()
    target = SessionHostTarget(session_id="sess-1", secret_hex=_SECRET_HEX)
    rec = await reconciler.reconcile_once(target, venue, passive=False)
    assert rec.outcome is ReconcileOutcome.ABSENT

    # 2. DEAD is excluded; UNKNOWN and ALIVE are preserved.
    regs = await venue.list_registrations("sess-1")
    assert [r.launch_id for r in regs] == ["c" * 32, _LAUNCH_ID]

    # 3. Remote stop_host() succeeds when the dead Host's stale hint is filtered out.
    dead_reg = HostRegistration(
        session_id="sess-1",
        launch_id="b" * 32,
        remote_port=50101,
        host_pid=4001,
        host_start_ticks=100,
        boot_id=_BOOT_ID,
    )
    assert await venue.stop_host(dead_reg) is True

    # 4. Local filter: excludes ABSENT and PID-reused PRESENT; preserves UNREADABLE & matching.
    local_candidates = [
        HostRegistration("sess-1", "1" * 32, 50101, 5001, 100, _BOOT_ID),
        HostRegistration("sess-1", "2" * 32, 50102, 5002, 200, _BOOT_ID),
        HostRegistration("sess-1", "3" * 32, 50103, 5003, 300, _BOOT_ID),
        HostRegistration("sess-1", "4" * 32, 50104, 5004, 400, _BOOT_ID),
    ]
    probe_map = {
        5001: (_ProcTicksState.ABSENT, None),
        5002: (_ProcTicksState.PRESENT, 999),  # PID reused
        5003: (_ProcTicksState.UNREADABLE, None),
        5004: (_ProcTicksState.PRESENT, 400),
    }
    kept = _filter_live_local_registrations(
        local_candidates,
        ticks_probe=lambda pid: probe_map[pid],
    )
    assert [r.launch_id for r in kept] == ["3" * 32, "4" * 32]


def test_default_bundle_builder_uses_private_cache_and_ignores_shared_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(mode=0o700)
    fake_tmp = tmp_path / "shared-tmp"
    fake_tmp.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("TMPDIR", str(fake_tmp))
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(fake_home / "AppData" / "Local"))

    from agent_remote_driver.session_host import bundle as driver_bundle

    planted_dir = fake_tmp / "agent-remote-driver-bundles"
    planted_dir.mkdir(parents=True)
    planted = planted_dir / driver_bundle.bundle_filename()
    planted.write_bytes(b"ATTACKER-PLANTED-PAYLOAD")

    built_path, _sha = _default_bundle_builder()
    assert built_path != planted
    assert built_path.read_bytes() != b"ATTACKER-PLANTED-PAYLOAD"
    assert built_path.parent.is_relative_to(fake_home)
    if sys.platform != "win32":
        assert (built_path.parent.stat().st_mode & 0o077) == 0
        assert (built_path.stat().st_mode & 0o077) == 0

        # Group-accessible or symlinked local cache directory must fail closed.
        unsafe_dir = tmp_path / "unsafe-cache"
        unsafe_dir.mkdir()
        os.chmod(unsafe_dir, 0o750)  # noqa: S103 -- intentionally testing unsafe-dir rejection
        with pytest.raises(PermissionError):
            _build_verified_local_bundle(unsafe_dir)

        link_dir = tmp_path / "link-cache"
        link_dir.symlink_to(built_path.parent)
        with pytest.raises(PermissionError):
            _build_verified_local_bundle(link_dir)


@pytest.mark.asyncio
async def test_mesh_ssh_open_tunnel_enables_redaction_and_drops_raw_ssh_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: list[dict[str, Any]] = []

    class _RecordingLocalForward:
        cleanup_pending = False

        def __init__(self, config: Any, remote_port: int, **kwargs: Any) -> None:
            captured_kwargs.append({"config": config, "remote_port": remote_port, **kwargs})

        async def establish(self) -> int:
            raise ConnectionError("ssh: Could not resolve hostname secret-host.internal")

    import ssh_manager

    monkeypatch.setattr(ssh_manager, "LocalForward", _RecordingLocalForward)
    monkeypatch.setattr(ssh_manager, "PrivateUnixForward", _RecordingLocalForward)
    remote = _MeshOnlyTransport(remote_home="/home/alice")
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="ssh:remote-1",
        child_argv=["copilot", "--acp", "--stdio"],
    )
    reg = HostRegistration("sess-1", _LAUNCH_ID, 51234, 4321, 9001, _BOOT_ID, _PIDNS)
    with pytest.raises(TransportUnavailableError) as exc_info:
        await venue.open_tunnel(reg)

    assert len(captured_kwargs) == 1
    if os.name != "posix":
        assert captured_kwargs[0]["redact_diagnostics"] is True
    assert "reverse_forwards" not in captured_kwargs[0]
    assert exc_info.value.__cause__ is None
    assert "secret-host.internal" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_shared_credential_relay_survives_closing_first_of_two_attachment_tunnels() -> None:
    @dataclass
    class _FakeRelay:
        starts: int = 0
        stops: int = 0

        async def start(self) -> None:
            self.starts += 1

        async def stop(self) -> None:
            self.stops += 1

    relay = _FakeRelay()
    forwards: list[_FakeForward] = []

    def forward_factory(_config: Any, _remote_port: int) -> _FakeForward:
        fwd = _FakeForward(local_port=48000 + len(forwards))
        forwards.append(fwd)
        return fwd

    remote = _FakeRemoteTransport(
        boundary="codespace",
        reverse_specs=["51234:127.0.0.1:51234"],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="codespace:cs-relay",
        child_argv=["copilot", "--acp", "--stdio"],
        forward_factory=forward_factory,
        relay_factory=lambda _cfg, _specs: [relay],
    )
    reg1 = HostRegistration("sess-1", _LAUNCH_ID, 51001, 4001, 100, _BOOT_ID, _PIDNS)
    reg2 = HostRegistration("sess-2", "a" * 32, 51002, 4002, 200, _BOOT_ID, _PIDNS)

    tunnel1 = await venue.open_tunnel(reg1)
    tunnel2 = await venue.open_tunnel(reg2)
    assert relay.starts == 1
    assert relay.stops == 0

    # Closing attachment 1 closes only its -L forward; shared relay stays alive for attachment 2.
    await tunnel1.close()
    assert forwards[0].cancel_calls == 1
    assert forwards[1].cancel_calls == 0
    assert relay.stops == 0

    await tunnel2.close()
    assert forwards[1].cancel_calls == 1
    assert relay.stops == 0

    # Explicit venue teardown stops the shared credential relay.
    await venue.aclose()
    assert relay.stops == 1


@pytest.mark.asyncio
async def test_retired_relay_supervisor_restarts_on_codespace_resume_preserving_healthy() -> None:
    @dataclass
    class _ResumeRelay:
        spec: str
        retired: bool = False
        start_error: Exception | None = None
        starts: int = 0
        stops: int = 0

        async def start(self) -> None:
            self.starts += 1
            if self.start_error is not None:
                raise self.start_error

        async def stop(self) -> None:
            self.stops += 1

    created: list[_ResumeRelay] = []
    fail_once = [True]

    def relay_factory(_cfg: Any, specs: list[str]) -> list[_ResumeRelay]:
        out: list[_ResumeRelay] = []
        for spec in specs:
            err: Exception | None = None
            if len(created) >= 2 and fail_once[0]:
                fail_once[0] = False
                err = ConnectionError("transient resume glitch")
            item = _ResumeRelay(spec=spec, start_error=err)
            created.append(item)
            out.append(item)
        return out

    remote = _FakeRemoteTransport(
        boundary="codespace",
        reverse_specs=["51001:127.0.0.1:51001", "51002:127.0.0.1:51002"],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="codespace:cs-resume",
        child_argv=["copilot", "--acp", "--stdio"],
        forward_factory=lambda _c, _p: _FakeForward(local_port=48100),
        relay_factory=relay_factory,
    )
    reg = HostRegistration("sess-1", _LAUNCH_ID, 51001, 4001, 100, _BOOT_ID, _PIDNS)

    t1 = await venue.open_tunnel(reg)
    await t1.close()
    assert len(created) == 2
    r1, r2 = created[0], created[1]
    assert r1.starts == 1 and r2.starts == 1

    # Simulate CodeSpace stop/resume without explicit teardown: r1 retired, r2 stayed healthy.
    r1.retired = True

    # First reattach attempt fails starting replacement relay -> retryable, r2 stays healthy.
    with pytest.raises(TransportUnavailableError):
        await venue.open_tunnel(reg)
    assert r1.stops == 1
    assert r2.stops == 0
    assert created[2].stops == 1  # failed replacement rolled back

    # Second reattach succeeds and restores relay for spec 1 without disturbing healthy r2.
    t2 = await venue.open_tunnel(reg)
    await t2.close()
    assert len(created) == 4
    assert created[3].spec == "51001:127.0.0.1:51001"
    assert created[3].starts == 1
    assert r2.stops == 0

    await venue.aclose()
    assert r2.stops == 1
    assert created[3].stops == 1


@pytest.mark.asyncio
async def test_failed_relay_startup_retains_unclosed_relays_for_retry_and_aclose() -> None:
    @dataclass
    class _FlakyRelay:
        spec: str
        start_error: Exception | None = None
        stop_errors: list[Exception] = field(default_factory=list)
        starts: int = 0
        stops: int = 0

        async def start(self) -> None:
            self.starts += 1
            if self.start_error is not None:
                raise self.start_error

        async def stop(self) -> None:
            self.stops += 1
            if self.stop_errors:
                raise self.stop_errors.pop(0)

    r1 = _FlakyRelay(
        "51001:127.0.0.1:51001",
        stop_errors=[RuntimeError("stop-1"), RuntimeError("stop-2")],
    )
    r2 = _FlakyRelay(
        "51002:127.0.0.1:51002",
        start_error=ConnectionError("bind failed"),
        stop_errors=[RuntimeError("stop-r2")],
    )
    factory_calls = 0

    def relay_factory(_cfg: Any, _specs: list[str]) -> list[_FlakyRelay]:
        nonlocal factory_calls
        factory_calls += 1
        return [r1, r2]

    remote = _FakeRemoteTransport(
        boundary="codespace",
        reverse_specs=["51001:127.0.0.1:51001", "51002:127.0.0.1:51002"],
    )
    venue = DriverRemoteVenueTransport(
        remote,
        venue_id="codespace:cs-flaky",
        child_argv=["copilot", "--acp", "--stdio"],
        relay_factory=relay_factory,
    )

    # Partial start fails -> both r1 and failing r2 are rolled back and retained on stop error.
    with pytest.raises(TransportUnavailableError, match="credential relay start failed"):
        await venue.ensure_relays()
    assert factory_calls == 1
    assert r1.stops == 1 and r2.stops == 1

    # Retry while r1 cleanup still fails -> raises pending-relay-cleanup without duplicating.
    with pytest.raises(TransportUnavailableError, match="pending-relay-cleanup"):
        await venue.ensure_relays()
    assert factory_calls == 1
    assert r1.stops == 2 and r2.stops == 2

    # Teardown via aclose() settles the remaining retained relay cleanly.
    await venue.aclose()
    assert r1.stops == 3 and r2.stops == 2


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc/<pid>/stat zombie check")
async def test_zombie_process_classified_dead_in_remote_script_and_local_probe() -> None:
    """An exited unreaped child (state Z) is classified dead locally and by remote probe script."""
    import subprocess

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        # Wait until kernel marks the exited, unreaped child as zombie ('Z').
        stat_path = Path(f"/proc/{proc.pid}/stat")
        ticks = 0
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            raw = stat_path.read_bytes()
            fields = raw.rpartition(b")")[2].split()
            if fields and fields[0] == b"Z":
                ticks = int(fields[19].decode("ascii"))
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("child process did not enter zombie state within timeout")

        # 1. Local probe treats zombie as ABSENT; filter excludes it; stop confirms exit.
        assert _probe_proc_start_ticks(proc.pid) == (_ProcTicksState.ABSENT, None)
        zombie_reg = HostRegistration(
            session_id="sess-z",
            launch_id=_LAUNCH_ID,
            remote_port=51234,
            host_pid=proc.pid,
            host_start_ticks=ticks,
            boot_id=_read_local_boot_id(),
        )
        assert _filter_live_local_registrations([zombie_reg]) == []
        assert await _stop_local_pid_verified(zombie_reg, wait_s=0.1) is True

        # 2. The remote observer classifies the real zombie PID as DEAD.
        res = subprocess.run(  # noqa: S603 -- constant inline probe script
            [sys.executable, "-I", "-S", "-c", REMOTE_PID_OBSERVER, f"{proc.pid}:{ticks}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert res.stdout.strip() == "DEAD"
    finally:
        proc.wait(timeout=5)


@pytest.mark.asyncio
async def test_remote_launch_passes_secret_on_stdin_only_and_preserves_secret_on_lost_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bundle = tmp_path / "session-host-0000111122223333.pyz"
    fake_bundle.write_bytes(b"bundle")
    forwards: list[_FakeForward] = []

    def factory(_config: Any, _remote_port: int) -> _FakeForward:
        fwd = _FakeForward(local_port=46000 + len(forwards))
        forwards.append(fwd)
        return fwd

    remote = _FakeRemoteTransport(
        boundary="container",
        verify_verdicts=["MATCH"],
        run_replies=[
            (0, _prepare_json(), ""),
            (0, _ready_line(port=55555, host_pid=7777, host_start_ticks=12345), ""),
            (0, _prepare_json(), ""),
            RuntimeError("ssh channel dropped after fork"),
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
        forward_factory=factory,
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

    launch_calls = [(c, s) for c, s in remote.commands if "--launch-v2" in c]
    assert len(launch_calls) == 1
    assert not launch_calls[0][0].startswith("bash -lc ")
    assert _SECRET_HEX not in launch_calls[0][0]
    assert "CUSTOM_FLAG=" in launch_calls[0][0]
    assert launch_calls[0][1] == (_SECRET_HEX + "\n").encode("ascii")

    # Configured POSIX login shell (sh/zsh) wraps with that shell; non-POSIX shell refuses.
    sh_remote = _FakeRemoteTransport(
        boundary="ssh",
        verify_verdicts=["MATCH"],
        run_replies=[
            (0, _prepare_json(), ""),
            (0, _ready_line(port=55557, host_pid=7779, host_start_ticks=12347), ""),
        ],
    )
    sh_venue = DriverRemoteVenueTransport(
        sh_remote,
        venue_id="ssh:sh-box",
        child_argv=["copilot", "--acp", "--stdio"],
        login_shell="sh",
        bundle_builder=lambda: (fake_bundle, "0000" * 16),
    )
    await sh_venue.launch(session_id="sess-1", launch_id=_LAUNCH_ID, secret_hex=_SECRET_HEX)
    sh_launch_cmds = [c for c, _ in sh_remote.commands if "--launch-v2" in c]
    assert len(sh_launch_cmds) == 1
    assert sh_launch_cmds[0].startswith("sh -lc ")

    with pytest.raises(ValueError, match="unsupported POSIX login shell"):
        DriverRemoteVenueTransport(
            sh_remote,
            venue_id="ssh:win-box",
            child_argv=["copilot", "--acp", "--stdio"],
            login_shell="pwsh",
        )

    # Lost ready reply preserves the launch secret so stop_host() authenticates cleanly.
    lost_launch_id = "c" * 32
    lost_secret = "e" * 64
    with pytest.raises(TransportUnavailableError):
        await venue.launch(
            session_id="sess-1",
            launch_id=lost_launch_id,
            secret_hex=lost_secret,
        )

    terminate_auths: list[str] = []

    async def ok_terminate(
        _host: str, _port: int, auth: Any, _expected: Any, **_kwargs: Any,
    ) -> tuple[str, int]:
        terminate_auths.append(auth.launch_id)
        return ("complete", 0)

    monkeypatch.setattr(far_side_client, "terminate", ok_terminate)
    discovered_reg = HostRegistration(
        session_id="sess-1",
        launch_id=lost_launch_id,
        remote_port=55556,
        host_pid=7778,
        host_start_ticks=12346,
        boot_id=_BOOT_ID,
        pidns=_PIDNS,
    )
    assert await venue.stop_host(discovered_reg) is True
    assert terminate_auths == [lost_launch_id]

    with pytest.raises(RuntimeError, match="policy-refused"):
        await venue.launch(session_id="sess-1", launch_id="d" * 32, secret_hex=_SECRET_HEX)

    with pytest.raises(ValueError, match="invalid environment variable name"):
        await venue.launch(
            session_id="sess-1",
            launch_id=_LAUNCH_ID,
            secret_hex=_SECRET_HEX,
            env={"BAD;KEY": "1"},
        )


@pytest.mark.asyncio
async def test_stop_host_retains_failed_and_cancelled_tunnels_and_settles_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bundle = tmp_path / "session-host-aaaa1111bbbb2222.pyz"
    fake_bundle.write_bytes(b"bundle")
    forwards: list[_FakeForward] = []
    next_errors: list[list[BaseException]] = [
        [RuntimeError("close-fail-1"), RuntimeError("close-fail-2")],
        [asyncio.CancelledError()],
        [],
    ]

    def factory(_config: Any, _remote_port: int) -> _FakeForward:
        errs = next_errors.pop(0) if next_errors else []
        fwd = _FakeForward(local_port=46000 + len(forwards), cancel_errors=errs)
        forwards.append(fwd)
        return fwd

    remote = _FakeRemoteTransport(
        boundary="container",
        verify_verdicts=["MATCH"],
        run_replies=[
            (0, _list_json(hints=[]), ""),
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
    reg = HostRegistration(
        session_id="sess-1",
        launch_id=_LAUNCH_ID,
        remote_port=51234,
        host_pid=4321,
        host_start_ticks=9001,
        boot_id=_BOOT_ID,
        pidns=_PIDNS,
    )

    async def ok_terminate(*_args: Any, **_kwargs: Any) -> tuple[str, int]:
        return ("complete", 0)

    monkeypatch.setattr(far_side_client, "terminate", ok_terminate)

    # 1. Terminate succeeds, tunnel.close() fails -> handle retained, returns False.
    venue.register_secret("sess-1", _LAUNCH_ID, _SECRET_HEX)
    assert await venue.stop_host(reg) is False
    assert len(forwards) == 1
    assert forwards[0].cancel_calls == 1

    # 2. Retry while retained tunnel still fails close -> raises without opening a 2nd tunnel.
    with pytest.raises(TransportUnavailableError, match="pending-tunnel-cleanup"):
        await venue.stop_host(reg)
    assert len(forwards) == 1
    assert forwards[0].cancel_calls == 2

    # 3. Next retry settles the original tunnel first, then confirms Host absent via listing.
    assert await venue.stop_host(reg) is True
    assert len(forwards) == 1
    assert forwards[0].cancel_calls == 3

    # 4. CancelledError during tunnel.close() retains handle and settles via close_pending_tunnels.
    venue.register_secret("sess-1", _LAUNCH_ID, _SECRET_HEX)
    with pytest.raises(asyncio.CancelledError):
        await venue.stop_host(reg)
    assert len(forwards) == 2
    assert forwards[1].cancel_calls == 1

    await venue.close_pending_tunnels()
    assert forwards[1].cancel_calls == 2

    # 5. Unavailable terminate when registration still exists -> False and tunnel closed.
    venue.register_secret("sess-1", _LAUNCH_ID, _SECRET_HEX)

    async def unavailable_terminate(*_args: Any, **_kwargs: Any) -> tuple[str, int]:
        raise far_side_v2.FarSideError("unavailable")

    monkeypatch.setattr(far_side_client, "terminate", unavailable_terminate)
    assert await venue.stop_host(reg) is False
    assert len(forwards) == 3
    assert forwards[2].cancel_calls == 1

    # 6. ForwardTunnel retries close if cancel fails once, then becomes idempotent.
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
        boot_id_reader=lambda: _OLD_BOOT_ID,
        ticks_probe=lambda _pid: (_ProcTicksState.PRESENT, 5000),
        kill_fn=fake_kill,
    ) is True
    assert signals_sent == []

    # Unreadable process identity -> refuse to signal and do NOT report stop success.
    assert await _stop_local_pid_verified(
        base_reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_probe=lambda _pid: (_ProcTicksState.UNREADABLE, None),
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == []

    # Confirmed absent process -> report stop success without signaling.
    assert await _stop_local_pid_verified(
        base_reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_probe=lambda _pid: (_ProcTicksState.ABSENT, None),
        kill_fn=fake_kill,
    ) is True
    assert signals_sent == []

    # Missing current boot_id while PID alive -> refuse to signal, return False.
    assert await _stop_local_pid_verified(
        base_reg,
        boot_id_reader=lambda: None,
        ticks_probe=lambda _pid: (_ProcTicksState.PRESENT, 5000),
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == []

    # Missing recorded boot_id while PID alive -> refuse to signal, return False.
    missing_boot_reg = HostRegistration(
        session_id="sess-1",
        launch_id=_LAUNCH_ID,
        remote_port=51234,
        host_pid=9999,
        host_start_ticks=5000,
        boot_id=None,
    )
    assert await _stop_local_pid_verified(
        missing_boot_reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_probe=lambda _pid: (_ProcTicksState.PRESENT, 5000),
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == []

    # Recycled PID (different start_ticks) -> original host gone, never signal.
    assert await _stop_local_pid_verified(
        base_reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_probe=lambda _pid: (_ProcTicksState.PRESENT, 7777),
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
        ticks_probe=lambda _pid: (_ProcTicksState.PRESENT, 5000),
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == []

    # Unreadable status while polling after SIGTERM must NOT report stop success.
    unreadable_after_sig: list[tuple[_ProcTicksState, int | None]] = [
        (_ProcTicksState.PRESENT, 5000),
        (_ProcTicksState.UNREADABLE, None),
    ]

    def probe_unreadable_after_sig(_pid: int) -> tuple[_ProcTicksState, int | None]:
        if unreadable_after_sig:
            return unreadable_after_sig.pop(0)
        return _ProcTicksState.UNREADABLE, None

    assert await _stop_local_pid_verified(
        base_reg,
        wait_s=0.05,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_probe=probe_unreadable_after_sig,
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == [(9999, int(signal.SIGTERM))]
    signals_sent.clear()

    # Exact identity match -> sends SIGTERM and succeeds once process is confirmed ABSENT.
    ticks_state: list[tuple[_ProcTicksState, int | None]] = [
        (_ProcTicksState.PRESENT, 5000),
        (_ProcTicksState.ABSENT, None),
    ]

    def progressive_ticks(_pid: int) -> tuple[_ProcTicksState, int | None]:
        return ticks_state.pop(0) if ticks_state else (_ProcTicksState.ABSENT, None)

    assert await _stop_local_pid_verified(
        base_reg,
        wait_s=1.0,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_probe=progressive_ticks,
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


def _force_cleanup_registration(
    reg: HostRegistration | None,
    *,
    boot_id_reader: Callable[[], str | None] = _read_local_boot_id,
    ticks_reader: Callable[[int], int | None] = _read_proc_start_ticks,
    kill_fn: Callable[[int, int], None] = os.kill,
) -> bool:
    """Signal a leaked test Host only when boot_id and start_ticks match exactly."""
    if reg is None or reg.host_pid <= 1:
        return False
    if ticks_reader is _read_proc_start_ticks and sys.platform != "linux":
        return False
    current_boot = boot_id_reader()
    if current_boot is None or reg.boot_id is None or current_boot != reg.boot_id:
        return False
    if reg.host_start_ticks is None:
        return False
    actual_ticks = ticks_reader(reg.host_pid)
    if actual_ticks is None or actual_ticks != reg.host_start_ticks:
        return False
    sig = int(getattr(signal, "SIGKILL", signal.SIGTERM))
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        kill_fn(reg.host_pid, sig)
        return True
    return False


def test_cleanup_helper_never_signals_reused_or_unverified_pid() -> None:
    signals_sent: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        signals_sent.append((pid, sig))

    reg = HostRegistration(
        session_id="sess-e2e",
        launch_id=_LAUNCH_ID,
        remote_port=51234,
        host_pid=8888,
        host_start_ticks=4200,
        boot_id=_BOOT_ID,
    )

    assert _force_cleanup_registration(
        reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_reader=lambda _pid: 9999,
        kill_fn=fake_kill,
    ) is False
    assert _force_cleanup_registration(
        reg,
        boot_id_reader=lambda: None,
        ticks_reader=lambda _pid: 4200,
        kill_fn=fake_kill,
    ) is False
    assert _force_cleanup_registration(
        reg,
        boot_id_reader=lambda: _OLD_BOOT_ID,
        ticks_reader=lambda _pid: 4200,
        kill_fn=fake_kill,
    ) is False
    assert signals_sent == []

    assert _force_cleanup_registration(
        reg,
        boot_id_reader=lambda: _BOOT_ID,
        ticks_reader=lambda _pid: 4200,
        kill_fn=fake_kill,
    ) is True
    assert len(signals_sent) == 1
    assert signals_sent[0][0] == 8888


def _reg_alive(reg: HostRegistration) -> bool:
    if reg.host_start_ticks is None or reg.boot_id is None:
        return False
    if _read_local_boot_id() != reg.boot_id:
        return False
    return _read_proc_start_ticks(reg.host_pid) == reg.host_start_ticks


def _wait_reg_gone(reg: HostRegistration, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _reg_alive(reg):
            return True
        time.sleep(0.05)
    return not _reg_alive(reg)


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
    launched_reg: HostRegistration | None = None
    connected1: ConnectedHost | None = None
    connected2: ConnectedHost | None = None
    try:
        reg = await transport1.launch(
            session_id=session_id,
            launch_id=launch_id,
            secret_hex=secret_hex,
        )
        launched_reg = reg
        assert _reg_alive(reg)
        assert reg.host_start_ticks is not None and reg.boot_id is not None

        # Secret must never appear in /proc/<pid>/cmdline or /proc/<pid>/environ.
        secret_bytes = secret_hex.encode("ascii")
        assert secret_bytes not in Path(f"/proc/{reg.host_pid}/cmdline").read_bytes()
        assert secret_bytes not in Path(f"/proc/{reg.host_pid}/environ").read_bytes()

        # Live registration file discovery finds the launched SessionHost.
        listed = await transport1.list_registrations(session_id)
        assert len(listed) == 1
        assert listed[0].launch_id == launch_id
        assert listed[0].host_pid == reg.host_pid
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
        assert _reg_alive(reg)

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
        assert connected2.registration.host_pid == reg.host_pid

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
        assert _wait_reg_gone(reg)
        launched_reg = None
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
        _force_cleanup_registration(launched_reg)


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
    launched_reg: HostRegistration | None = None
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
        launched_reg = regs_before[0]
        assert _reg_alive(launched_reg)

        out1 = await actor.submit("hello-1", dedup_key="p-1")
        assert out1["echo"] == "hello-1"

        # Simulate SSH/socket disconnect without touching the detached SessionHost.
        await actor.on_disconnect("simulated-transport-drop")
        assert _reg_alive(launched_reg)

        # Next prompt transparently waits/reattaches to the SAME detached SessionHost.
        out2 = await actor.submit("hello-2", dedup_key="p-2")
        assert out2["echo"] == "hello-2"
        regs_after = await transport.list_registrations("sess-engine-e2e")
        assert len(regs_after) == 1
        assert regs_after[0].host_pid == launched_reg.host_pid
        assert actor.snapshot().launch_id == start_snap.launch_id
        assert actor.snapshot().state is SessionState.IDLE

        # Idempotent stop drains the real SessionHost and cleans up registrations.
        stop1 = await actor.stop(dedup_key="stop-1")
        assert stop1.state is SessionState.STOPPED
        assert _wait_reg_gone(launched_reg)
        launched_reg = None
        assert await transport.list_registrations("sess-engine-e2e") == []
        stop2 = await actor.stop(dedup_key="stop-1")
        assert stop2.state is SessionState.STOPPED
    finally:
        await engine.shutdown()
        _force_cleanup_registration(launched_reg)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="v2 detached SessionHost requires Linux")
async def test_real_same_boot_sigkill_host_is_filtered_and_replaced(
    real_driver_bundle: Path,
    tmp_path: Path,
) -> None:
    """A Host killed mid-boot leaves stale JSON; listing filters it so replacement succeeds."""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)

    session_id = "core-v2-crash-1"
    transport = LocalDriverVenueTransport(
        child_argv=[sys.executable, "-c", _ECHO],
        cwd=str(workspace),
        policy_context=_POLICY_CONTEXT,
        bundle_path=real_driver_bundle,
        base_env={"HOME": str(home)},
    )
    reg1: HostRegistration | None = None
    reg2: HostRegistration | None = None
    try:
        launch1 = far_side_v2.new_launch_id()
        secret1 = far_side_v2.new_launch_secret()
        reg1 = await transport.launch(
            session_id=session_id,
            launch_id=launch1,
            secret_hex=secret1,
        )
        assert _reg_alive(reg1)

        # Abruptly SIGKILL the Host (identity-verified) so its registration JSON remains on disk.
        assert _force_cleanup_registration(reg1) is True
        assert _wait_reg_gone(reg1)
        reg1 = None

        # Registration file is still on disk, yet live listing filters the dead PID -> ABSENT.
        assert await transport.list_registrations(session_id) == []
        rec = await RegistrationReconciler().reconcile_once(
            SessionHostTarget(session_id=session_id, secret_hex=secret1, launch_id=launch1),
            transport,
        )
        assert rec.outcome is ReconcileOutcome.ABSENT

        # Replacement Host launches cleanly for the same session.
        launch2 = far_side_v2.new_launch_id()
        secret2 = far_side_v2.new_launch_secret()
        reg2 = await transport.launch(
            session_id=session_id,
            launch_id=launch2,
            secret_hex=secret2,
        )
        assert _reg_alive(reg2)
        assert [r.launch_id for r in await transport.list_registrations(session_id)] == [launch2]
        assert await transport.stop_host(reg2) is True
        assert _wait_reg_gone(reg2)
        reg2 = None
    finally:
        _force_cleanup_registration(reg1)
        _force_cleanup_registration(reg2)
