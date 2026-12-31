"""Actual Windows launch probes must retire before the receiver returns its lease."""

import asyncio
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING

import pytest

from agent_procutil import no_window_kwargs
from agent_ssh import gateway_native, gateway_sshd
from agent_ssh_service import native_receiver
from ssh_manager.config_sources import SSHConfig

if TYPE_CHECKING:
    from services.ssh.tests.conftest import key
    from services.ssh.tests.test_native_receiver import policy
else:
    from conftest import key
    from test_native_receiver import policy

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Native Windows probe Job custody")


class Pins:
    def __init__(self) -> None:
        self.kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        self.kernel.GetProcessTimes.restype = wintypes.BOOL
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.TerminateProcess.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.handles: list[int] = []

    def add(self, pid: int, expected_birth: int) -> None:
        handle = self.kernel.OpenProcess(0x00101001, False, pid)
        assert handle, "Fixture process handle unavailable"
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        try:
            assert self.kernel.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(kernel), ctypes.byref(user),
            )
            assert (created.dwHighDateTime << 32) | created.dwLowDateTime == expected_birth
        except BaseException:
            self.kernel.CloseHandle(handle)
            raise
        self.handles.append(handle)

    def retired(self) -> bool:
        return bool(self.handles) and all(
            self.kernel.WaitForSingleObject(handle, 0) == 0 for handle in self.handles
        )

    def close(self) -> None:
        for handle in self.handles:
            try:
                if self.kernel.WaitForSingleObject(handle, 0) == 258:
                    self.kernel.TerminateProcess(handle, 1)
                assert self.kernel.WaitForSingleObject(handle, 5000) == 0
            finally:
                self.kernel.CloseHandle(handle)
        self.handles.clear()


@pytest.mark.parametrize("operation", ["observation", "forward"])
@pytest.mark.parametrize("stage", ["-G", "-V"])
@pytest.mark.parametrize("cancel", [False, True])
def test_windows_launch_probe_settles_before_receiver_lease_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    operation: str, stage: str, cancel: bool,
) -> None:
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe"
    executable = tmp_path / "fixture-ssh.exe"
    subprocess.run(
        [str(compiler), "/nologo", "/target:exe", "/out:" + str(executable),
         str(Path(__file__).with_name("fixtures") / "windows_config_probe.cs")],
        capture_output=True, check=True, timeout=30, **no_window_kwargs(),
    )
    marker = tmp_path / "probe"
    environment = {
        **os.environ, "SSH_FIXTURE_PROBE_MARKER": str(marker), "SSH_FIXTURE_PROBE_STAGE": stage,
    }
    descriptor = {
        "schema": 1, "backend": "openssh-reverse", "machine": "receiver",
        "gateway_user": "owner", "host_key": key(7), "server_port": 22, "relay_port": 24001,
        "peers": [{"machine": "receiver", "relay_port": 24001}],
    }
    ingress = {"version": 2, "native_gateway": descriptor, "machine": "receiver", "port": 24107}
    transport = SSHConfig(
        host_alias="gateway-a", user="owner", config_file="none",
        extra_options={"Hostname": "gateway.invalid", "ProxyCommand": "fixture-provider --stdio"},
        process_env=environment,
    )
    pins = Pins()
    released: list[bool] = []
    events: list[str] = []
    monkeypatch.setattr(native_receiver, "private_directory", lambda _: None)
    monkeypatch.setattr(native_receiver, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(native_receiver, "SingleInstance", lambda *a, **k: SimpleNamespace(
        acquire=lambda: events.append("lease-acquire"),
        release=lambda: released.append(pins.retired()),
    ))
    selected = policy(tmp_path)
    monkeypatch.setattr(type(selected), "ingress", lambda _: ingress)

    async def resolve(*args: Any) -> SSHConfig:
        return transport

    monkeypatch.setattr(native_receiver, "_resolve_transport", resolve)
    from ssh_manager import forward, proxy, relay_channel

    original_exec_args = forward.build_remote_exec_args
    original_forward_args = forward.build_forward_ssh_args

    def exec_args(*args: Any, **kwargs: Any) -> list[str]:
        result = original_exec_args(*args, **kwargs)
        result[0] = str(executable)
        return result

    def forward_args(*args: Any, **kwargs: Any) -> list[str]:
        result = original_forward_args(*args, **kwargs)
        result[0] = str(executable)
        return result

    monkeypatch.setattr(forward, "build_remote_exec_args", exec_args)
    monkeypatch.setattr(relay_channel, "build_forward_ssh_args", forward_args)
    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    if operation == "forward":
        observed = gateway_native.Observation(
            gateway_native._encode(descriptor), gateway_native._encode({"peers": [{
                "machine": "receiver", "user": "owner", "public_key": key(1), "host_key": key(8),
            }]}),
        )

        async def observe(*args: Any) -> gateway_native.Observation:
            return observed

        monkeypatch.setattr(native_receiver.PublicObserver, "__call__", observe)
        monkeypatch.setattr(gateway_sshd, "start", lambda *a, **k: SimpleNamespace(
            ready=lambda: True, process=SimpleNamespace(poll=lambda: None),
            close=lambda: events.append("listener-close"),
        ))

    async def exercise() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(native_receiver.run(selected, stop=stop))
        try:
            async def ready() -> None:
                while not marker.exists() or not marker.with_suffix(".child").exists():
                    if running.done():
                        await running
                        raise AssertionError("Receiver ended before the selected launch probe")
                    await asyncio.sleep(.01)

            await asyncio.wait_for(ready(), 10)
            values = [int(value) for value in marker.read_text().splitlines()]
            with pytest.raises(AssertionError):
                pins.add(values[0], values[1] + 1)
            assert not pins.handles
            pins.add(values[0], values[1])
            pins.add(values[2], values[3])
            assert values[4] == 0 and marker.with_suffix(".child").read_text() == "0"
            started = time.monotonic()
            if cancel:
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(running, 10)
            else:
                stop.set()
                await asyncio.wait_for(running, 10)
            assert time.monotonic() - started < 10
            assert released == [True] and pins.retired()
            if operation == "forward":
                assert events[-1] == "listener-close"
        finally:
            stop.set()
            pins.close()
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    handlers = {value: signal.getsignal(value) for value in (signal.SIGINT, signal.SIGTERM)}
    try:
        asyncio.run(exercise())
    finally:
        for value, handler in handlers.items():
            signal.signal(value, handler)
