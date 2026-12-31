"""Tests for opt-in Windows low_integrity spawn in proxy and relay_channel."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from ssh_manager import SSHConfig, profile_probe, proxy, proxy_jump
from ssh_manager.relay_channel import SupervisedRelayForward

_CTYPES: Any = ctypes


@pytest.mark.asyncio
async def test_create_ssh_subprocess_low_integrity_fails_closed_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(proxy, "_is_windows", lambda: False)
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    with pytest.raises(NotImplementedError, match="only supported on Windows"):
        await proxy.create_ssh_subprocess(
            "ssh", "host", config=SSHConfig("host"), low_integrity=True,
        )
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_ssh_subprocess_low_integrity_rejects_non_bool() -> None:
    with pytest.raises(ValueError, match="boolean"):
        await proxy.create_ssh_subprocess(
            "ssh", "host", config=SSHConfig("host"), low_integrity="yes",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_create_ssh_subprocess_default_omits_low_integrity_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[dict[str, Any]] = []
    fake_proc = Mock(pid=42, returncode=0, wait=AsyncMock(return_value=0))

    async def fake_spawn(*args: Any, **kwargs: Any) -> tuple[Any, None]:
        recorded.append(dict(kwargs))
        return fake_proc, None

    monkeypatch.setattr(proxy, "_is_windows", lambda: False)
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", fake_spawn)
    proc = await proxy.create_ssh_subprocess("ssh", "host", config=SSHConfig("host"))
    assert proc is fake_proc
    assert len(recorded) == 1
    assert "low_integrity" not in recorded[0]
    assert "require_job" not in recorded[0]


@pytest.mark.asyncio
async def test_windows_proxy_broker_propagates_low_integrity_and_require_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    child_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    brokers: list[proxy._ProxyBroker] = []

    fake_proc = Mock(pid=101, returncode=0, wait=AsyncMock(return_value=0))

    async def fake_spawn(*args: Any, **kwargs: Any) -> tuple[Any, None]:
        if args and args[0] == "ssh":
            root_calls.append((args, dict(kwargs)))
        else:
            child_calls.append((args, dict(kwargs)))
        return fake_proc, None

    class RecordingBroker(proxy._ProxyBroker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            brokers.append(self)

    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    monkeypatch.setattr(proxy, "_ProxyBroker", RecordingBroker)
    monkeypatch.setattr(
        proxy, "prepare_windows_launch",
        AsyncMock(side_effect=lambda args, cfg, *a, **k: (list(args), cfg)),
    )
    monkeypatch.setattr(proxy, "resolve_jump_route", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_resolve_shell", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_split_windows_command", lambda cmd: ["cloudflared", "access"])
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", fake_spawn)

    cfg = SSHConfig(host_alias="gateway", proxy_command="cloudflared access")
    proc = await proxy.create_ssh_subprocess("ssh", "gateway", config=cfg, low_integrity=True)
    assert proc is fake_proc
    assert len(root_calls) == 1
    assert root_calls[0][1]["low_integrity"] is True
    assert root_calls[0][1]["require_job"] is True
    assert len(brokers) == 1
    assert brokers[0]._low_integrity is True
    assert brokers[0]._require_job is True

    # Trigger _ProxyBroker._spawn_child directly to verify proxy child kwargs.
    child_proc, _ = await brokers[0]._spawn_child()
    assert child_proc is fake_proc
    assert len(child_calls) == 1
    assert child_calls[0][1]["low_integrity"] is True
    assert child_calls[0][1]["require_job"] is True
    await brokers[0].close()


@pytest.mark.asyncio
async def test_relay_channel_forwards_low_integrity_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeProc:
        pid = 555
        returncode: int | None = None
        stderr = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            self.returncode = 0
            return b"", b""

    async def fake_create(*args: Any, **kwargs: Any) -> FakeProc:
        calls.append(dict(kwargs))
        return FakeProc()

    monkeypatch.setattr("ssh_manager.relay_channel.create_ssh_subprocess", fake_create)
    monkeypatch.setattr("ssh_manager.relay_channel._READY_SETTLE_MAX", 0.01)

    with pytest.raises(ValueError, match="boolean"):
        SupervisedRelayForward(SSHConfig("host"), 9000, low_integrity="yes")  # type: ignore[arg-type]

    default_relay = SupervisedRelayForward(SSHConfig("host"), 9000, ready_timeout=0.05)
    await default_relay.establish()
    await default_relay.stop()
    assert "low_integrity" not in calls[-1]

    low_relay = SupervisedRelayForward(
        SSHConfig("host"), 9000, ready_timeout=0.05, low_integrity=True,
    )
    await low_relay.establish()
    await low_relay.stop()
    assert calls[-1]["low_integrity"] is True


@pytest.mark.asyncio
async def test_low_integrity_propagates_to_preparation_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    capture_calls: list[tuple[list[str], dict[str, Any]]] = []

    async def fake_capture(
        arguments: list[str], **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        capture_calls.append((list(arguments), dict(kwargs)))
        if "-V" in arguments:
            return subprocess.CompletedProcess(arguments, 0, "", "OpenSSH_for_Windows_9.5p1")
        if "hop1" in arguments:
            return subprocess.CompletedProcess(
                arguments, 0,
                "hostname hop1.example\nport 22\nproxyjump hop2\n", "",
            )
        if "hop2" in arguments:
            return subprocess.CompletedProcess(
                arguments, 0, "hostname hop2.example\nport 22\n", "",
            )
        return subprocess.CompletedProcess(
            arguments, 0,
            "hostname target.example\nport 22\nproxyjump hop1\n", "",
        )

    fake_ssh = tmp_path / "ssh.exe"
    fake_ssh.write_text("", encoding="utf-8")
    monkeypatch.setattr(profile_probe, "capture", fake_capture)
    monkeypatch.setattr(proxy, "_CLIENT_SHELLS", {})

    prepared_args, prepared_cfg = await proxy_jump.prepare_windows_launch(
        [str(fake_ssh), "target"], SSHConfig("target"), str(fake_ssh), low_integrity=True,
    )
    assert prepared_args == (str(fake_ssh), "target")
    route = await proxy_jump.resolve_jump_route(
        prepared_cfg, str(fake_ssh), low_integrity=True,
    )
    assert route is not None and route.upstream is not None
    assert await proxy._resolve_shell(str(fake_ssh), low_integrity=True) is None
    assert len(capture_calls) == 4
    assert all(call_kwargs.get("low_integrity") is True for _, call_kwargs in capture_calls)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows low-integrity probe enforcement")
@pytest.mark.asyncio
async def test_windows_profile_probe_capture_low_integrity_denies_medium_write(
    tmp_path: Path,
) -> None:
    protected = tmp_path / "medium_cache"
    protected.mkdir()
    advapi = _CTYPES.WinDLL("advapi32", use_last_error=True)
    kernel = _CTYPES.WinDLL("kernel32", use_last_error=True)
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorSacl.argtypes = [
        wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorSacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID

    sd = wintypes.LPVOID()
    assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "S:(ML;OICI;NW;;;ME)", 1, ctypes.byref(sd), None,
    )
    try:
        present, sacl, defaulted = wintypes.BOOL(), wintypes.LPVOID(), wintypes.BOOL()
        assert advapi.GetSecurityDescriptorSacl(
            sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted),
        ) and present.value
        assert advapi.SetNamedSecurityInfoW(str(protected), 1, 0x10, None, None, None, sacl) == 0
    finally:
        kernel.LocalFree(sd)

    write_script = (
        "from pathlib import Path; import sys\n"
        "try:\n"
        "    Path(sys.argv[1]).write_text('mutated', encoding='utf-8')\n"
        "    print('WROTE')\n"
        "except PermissionError:\n"
        "    print('DENIED')\n"
    )
    denied_target = protected / "match-exec-cache.json"
    low_result = await profile_probe.capture(
        [sys.executable, "-c", write_script, str(denied_target)],
        timeout=15, low_integrity=True,
    )
    assert low_result.returncode == 0
    assert low_result.stdout.strip() == "DENIED"
    assert not denied_target.exists()

    normal_target = protected / "normal-write.json"
    normal_result = await profile_probe.capture(
        [sys.executable, "-c", write_script, str(normal_target)],
        timeout=15, low_integrity=False,
    )
    assert normal_result.returncode == 0
    assert normal_result.stdout.strip() == "WROTE"
    assert normal_target.read_text(encoding="utf-8") == "mutated"


def test_ssh_profile_source_low_integrity_refuses_sync_get_and_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager.config_sources import SSHProfileSource

    ran = Mock(side_effect=AssertionError("sync profile probe must not be called"))
    monkeypatch.setattr("ssh_manager.config_sources.run_caller_owned", ran)

    with pytest.raises(ValueError, match="boolean"):
        SSHProfileSource("host", low_integrity="yes")  # type: ignore[arg-type]

    source = SSHProfileSource("host", low_integrity=True)
    with pytest.raises(NotImplementedError, match="get_ssh_config_async"):
        source.get_ssh_config()
    with pytest.raises(NotImplementedError, match="get_ssh_config_async"):
        source.refresh()
    ran.assert_not_called()

