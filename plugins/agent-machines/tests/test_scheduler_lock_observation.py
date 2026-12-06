"""Recorded lock observations use fixture files and inert process probes."""

from __future__ import annotations

import ctypes
import errno
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import fleet_update_state, self_update_state
from agent_machines import scheduler_retirement as retirement


def _record(home: Path, contents: bytes = b'{"pid": 42}') -> Path:
    path = self_update_state.lock_path("sweep", home)
    path.parent.mkdir(parents=True)
    path.write_bytes(contents)
    return path


def _probe(monkeypatch: pytest.MonkeyPatch, *, alive: bool) -> list[int]:
    calls: list[int] = []

    def observe(pid: int) -> bool:
        calls.append(pid)
        return alive

    monkeypatch.setattr(retirement, "_recorded_pid_alive", observe)
    return calls


@pytest.mark.parametrize("kind,tier", [("self", "watchdog"), ("self", "sweep"), ("fleet", "sweep")])
def test_absent_lock_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, tier: str,
) -> None:
    home = tmp_path / "absent"
    calls = _probe(monkeypatch, alive=True)
    assert retirement.live_tier_lock_owner(kind, tier, home) is None
    assert calls == []
    assert not home.exists()


@pytest.mark.parametrize("kind,tier", [("fleat", "sweep"), ("self", "../sweep"), ("fleet", "watchdog")])
def test_unknown_lock_selector_refuses_without_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, tier: str,
) -> None:
    def forbidden(*args: object) -> Any:
        raise AssertionError("invalid selector must not read")

    monkeypatch.setattr(retirement.LinuxUnitProof, "capture", forbidden)
    with pytest.raises(retirement.RetirementRefused, match="unknown"):
        retirement.live_tier_lock_owner(kind, tier, tmp_path)


@pytest.mark.parametrize("alive", [False, True])
@pytest.mark.parametrize("kind,tier", [("self", "watchdog"), ("self", "sweep"), ("fleet", "sweep")])
def test_canonical_record_observation_preserves_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, tier: str, alive: bool,
) -> None:
    state = fleet_update_state if kind == "fleet" else self_update_state
    path = state.lock_path(tier, tmp_path)
    path.parent.mkdir(parents=True)
    contents = b'{"pid": 4294967295, "owner": "fixture"}\n'
    path.write_bytes(contents)
    before = path.stat()
    calls = _probe(monkeypatch, alive=alive)
    assert retirement.live_tier_lock_owner(kind, tier, tmp_path) == (0xFFFFFFFF if alive else None)
    assert calls == [0xFFFFFFFF]
    assert path.read_bytes() == contents
    assert path.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("contents", [
    b"", b"\xff", b'{"pid": 42', b"[]", b"null", b"42", b"{}",
    b'{"pid": true}', b'{"pid": "42"}', b'{"pid": 1.0}', b'{"pid": 0}',
    b'{"pid": -1}', b'{"pid": 4294967296}', b'{"pid": 42, "pid": 43}',
    b'{"pid": 42, "extra": NaN}', b'{"pid": 42, "extra": Infinity}',
])
def test_invalid_record_never_probes_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: bytes,
) -> None:
    path = _record(tmp_path, contents)
    calls = _probe(monkeypatch, alive=False)
    with pytest.raises(retirement.RetirementRefused):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert calls == []
    assert path.read_bytes() == contents


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFDIR, stat.S_IFIFO])
def test_nonregular_lock_refuses_before_read_or_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int,
) -> None:
    monkeypatch.setattr(Path, "lstat", lambda self: os.stat_result((mode,) + (0,) * 9))
    calls = _probe(monkeypatch, alive=False)
    with pytest.raises(retirement.RetirementRefused, match="ordinary file"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert calls == []


def test_unreadable_record_is_not_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _record(tmp_path)

    def denied(*args: object, **kwargs: object) -> int:
        raise PermissionError(errno.EACCES, "fixture")

    monkeypatch.setattr(os, "open", denied)
    calls = _probe(monkeypatch, alive=False)
    with pytest.raises(retirement.RetirementRefused, match="cannot be observed"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert calls == []
    assert path.exists()


@pytest.mark.parametrize("alive", [False, True])
@pytest.mark.parametrize("change", ["replace", "remove", "modify"])
def test_record_change_during_probe_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, alive: bool,
) -> None:
    path = _record(tmp_path)

    def observe(pid: int) -> bool:
        if change == "replace":
            other = tmp_path / "replacement"
            other.write_bytes(path.read_bytes())
            other.replace(path)
        elif change == "remove":
            path.unlink()
        else:
            path.write_bytes(b'{"pid": 43}')
        return alive

    monkeypatch.setattr(retirement, "_recorded_pid_alive", observe)
    with pytest.raises(retirement.RetirementRefused, match="changed"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)


def test_record_appearing_after_absent_snapshot_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = retirement.LinuxUnitProof.capture

    def appear(paths: tuple[Path, ...]) -> retirement.LinuxUnitProof:
        proof = capture(paths)
        _record(tmp_path)
        return proof

    monkeypatch.setattr(retirement.LinuxUnitProof, "capture", appear)
    calls = _probe(monkeypatch, alive=False)
    with pytest.raises(retirement.RetirementRefused, match="changed"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert calls == []


@pytest.mark.parametrize("error", [None, ProcessLookupError(errno.ESRCH, "gone")])
def test_posix_signal_zero_distinguishes_live_and_gone(
    monkeypatch: pytest.MonkeyPatch, error: OSError | None,
) -> None:
    monkeypatch.setattr(retirement, "sys", SimpleNamespace(platform="linux"))
    calls: list[tuple[int, int]] = []

    def signal(pid: int, number: int) -> None:
        calls.append((pid, number))
        if error is not None:
            raise error

    monkeypatch.setattr(os, "kill", signal)
    assert retirement._recorded_pid_alive(42) is (error is None)
    assert calls == [(42, 0)]


@pytest.mark.parametrize("error", [
    PermissionError(errno.EPERM, "unknown"), OSError(errno.EIO, "unknown"),
    OverflowError("outside native pid_t"),
])
def test_posix_probe_failure_is_not_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    path = _record(tmp_path)
    monkeypatch.setattr(retirement, "sys", SimpleNamespace(platform="darwin"))

    def signal(pid: int, number: int) -> None:
        assert (pid, number) == (42, 0)
        raise error

    monkeypatch.setattr(os, "kill", signal)
    with pytest.raises(retirement.RetirementRefused, match="cannot be observed"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert path.read_bytes() == b'{"pid": 42}'


class _NativeCall:
    def __init__(self, result: int | None) -> None:
        self.result = result
        self.calls: list[tuple[object, ...]] = []
        self.argtypes: list[type[Any]] = []
        self.restype: type[Any] | None = None

    def __call__(self, *args: object) -> int | None:
        self.calls.append(args)
        return self.result


def _windows_kernel(
    monkeypatch: pytest.MonkeyPatch, *, handle: int | None, error: int = 0, close: int = 1,
    wait: int = 258,
) -> SimpleNamespace:
    kernel = SimpleNamespace(
        OpenProcess=_NativeCall(handle), CloseHandle=_NativeCall(close),
        WaitForSingleObject=_NativeCall(wait),
    )
    monkeypatch.setattr(retirement, "sys", SimpleNamespace(platform="win32"))

    def load(name: str, *, use_last_error: bool) -> SimpleNamespace:
        assert name == "kernel32" and use_last_error
        return kernel

    monkeypatch.setattr(ctypes, "WinDLL", load, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)

    def forbidden_signal(*args: object) -> None:
        raise AssertionError("Windows must not use signal zero")

    monkeypatch.setattr(os, "kill", forbidden_signal)
    return kernel


def test_windows_high_bit_handle_uses_typed_query_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record(tmp_path)
    handle = 0x1234567887654321
    kernel = _windows_kernel(monkeypatch, handle=handle)
    assert retirement.live_tier_lock_owner("self", "sweep", tmp_path) == 42
    assert kernel.OpenProcess.calls == [(0x00100000, False, 42)]
    assert kernel.OpenProcess.argtypes == [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    assert kernel.OpenProcess.restype is ctypes.c_void_p
    assert kernel.WaitForSingleObject.calls == [(handle, 0)]
    assert kernel.WaitForSingleObject.argtypes == [ctypes.c_void_p, ctypes.c_uint32]
    assert kernel.WaitForSingleObject.restype is ctypes.c_uint32
    assert kernel.CloseHandle.calls == [(handle,)]
    assert kernel.CloseHandle.argtypes == [ctypes.c_void_p]
    assert kernel.CloseHandle.restype is ctypes.c_int


@pytest.mark.parametrize("error", [87, 5, 6, 0])
def test_windows_failed_open_only_classifies_nonexistent_pid_as_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int,
) -> None:
    path = _record(tmp_path)
    kernel = _windows_kernel(monkeypatch, handle=None, error=error)
    if error == 87:
        assert retirement.live_tier_lock_owner("self", "sweep", tmp_path) is None
    else:
        with pytest.raises(retirement.RetirementRefused, match=f"Windows error {error}"):
            retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert kernel.CloseHandle.calls == []
    assert kernel.WaitForSingleObject.calls == []
    assert path.read_bytes() == b'{"pid": 42}'


def test_windows_exited_process_with_retained_handle_is_not_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _record(tmp_path)
    handle = 0x1234567887654321
    kernel = _windows_kernel(monkeypatch, handle=handle, wait=0)
    assert retirement.live_tier_lock_owner("self", "sweep", tmp_path) is None
    assert kernel.CloseHandle.calls == [(handle,)]
    assert path.read_bytes() == b'{"pid": 42}'


@pytest.mark.parametrize("status", [0xFFFFFFFF, 128, 1])
def test_windows_failed_or_unknown_status_refuses_and_closes_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    path = _record(tmp_path)
    handle = 0x1234567887654321
    kernel = _windows_kernel(monkeypatch, handle=handle, wait=status, error=5)
    with pytest.raises(retirement.RetirementRefused, match=f"wait result {status}"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert kernel.CloseHandle.calls == [(handle,)]
    assert path.read_bytes() == b'{"pid": 42}'


def test_windows_failed_close_refuses_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record(tmp_path)
    kernel = _windows_kernel(monkeypatch, handle=0x12345678, close=0, error=6)
    with pytest.raises(retirement.RetirementRefused, match="handle close failed"):
        retirement.live_tier_lock_owner("self", "sweep", tmp_path)
    assert kernel.CloseHandle.calls == [(0x12345678,)]
