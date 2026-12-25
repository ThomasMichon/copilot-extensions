"""Fixture-owned proc files and syscall stubs; never inspect a host manager."""

from __future__ import annotations

from dataclasses import replace
import ctypes
import os
from pathlib import Path
import platform
import sys
from types import SimpleNamespace

import pytest

from agent_machines import systemd_process_defaults as process
from agent_machines.systemd_manager_reader import ManagerObservation, ManagerReadError

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux proc/OS reader")


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ManagerObservation:
    if sys.platform != "linux":
        pytest.skip("Linux proc/OS reader")
    pid = 12345
    directory = tmp_path / str(pid)
    directory.mkdir()
    uid = os.getuid()
    (directory / "status").write_text(
        f"Name:\tsystemd\nUmask:\t0077\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n",
    )
    (directory / "stat").write_text(f"{pid} (a name ) with spaces) S " + "0 " * 18 + "9876 0\n")
    (directory / "coredump_filter").write_text("00000033\n")
    (directory / "exe").write_bytes(b"\x7fELF\x02\x01\x01" + b"\0" * 11 + b"\x3e\0" + b"payload")
    monkeypatch.setattr(process, "_PROC", tmp_path)
    monkeypatch.setattr(process, "_ioprio", lambda target: (2, 6))
    for name, result in (
        ("getpriority", 4), ("sched_getscheduler", 0),
        ("sched_getparam", SimpleNamespace(sched_priority=0)),
    ):
        def syscall(*args: object, result: object = result) -> object:
            assert args[-1] == pid
            return result
        monkeypatch.setattr(os, name, syscall)
    return ManagerObservation(Path("/fixture/bus"), uid, "a" * 32, ":1.5", pid, ("/fixture",), ())


def test_read_addressed_process_not_agent_defaults(manager: ManagerObservation) -> None:
    value = process.read_process_defaults(manager)
    assert (value.pid, value.start_ticks, value.architecture, value.word_bits) == (
        12345, 9876, "x86-64", 64,
    )
    assert (value.coredump_filter, value.nice, value.io_scheduling_priority) == (0x33, 4, 6)
    assert value.umask == 0o077


@pytest.mark.parametrize("change", [
    "account", "mixed-uid", "start", "elf", "exec", "coredump", "linked-stat",
    "umask-missing", "umask-malformed", "umask-duplicate",
])
def test_unusable_process_evidence_refuses(
    manager: ManagerObservation, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    directory = process._PROC / str(manager.manager_pid)
    if change == "account":
        manager = replace(manager, account_uid=manager.account_uid + 1)
    elif change == "mixed-uid":
        uid = manager.account_uid
        (directory / "status").write_text(f"Uid:\t{uid}\t{uid + 1}\t{uid}\t{uid}\n")
    elif change == "start":
        original = process._identity
        calls = 0

        def identity(fd: int, expected: ManagerObservation) -> tuple[int, int]:
            nonlocal calls
            calls += 1
            start, umask = original(fd, expected)
            return start + calls, umask

        monkeypatch.setattr(process, "_identity", identity)
    elif change == "elf":
        (directory / "exe").write_bytes(b"not an executable")
    elif change == "exec":
        def exec_during_read(*args: object) -> int:
            path = directory / "exe"
            path.rename(directory / "saved-exe")
            path.write_bytes((directory / "saved-exe").read_bytes())
            return 4
        monkeypatch.setattr(os, "getpriority", exec_during_read)
    elif change == "coredump":
        (directory / "coredump_filter").write_text("-1\n")
    elif change.startswith("umask-"):
        path = directory / "status"
        replacement = {
            "umask-missing": "",
            "umask-malformed": "Umask:\t0088\n",
            "umask-duplicate": "Umask:\t0077\nUmask:\t0022\n",
        }[change]
        path.write_text(path.read_text().replace("Umask:\t0077\n", replacement))
    else:
        (directory / "stat").rename(directory / "saved-stat")
        (directory / "stat").symlink_to(directory / "saved-stat")
    with pytest.raises(ManagerReadError):
        process.read_process_defaults(manager)


def test_changed_umask_discards_process_evidence(
    manager: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = process._PROC / str(manager.manager_pid) / "status"

    def change_during_read(*args: object) -> int:
        path.write_text(path.read_text().replace("Umask:\t0077", "Umask:\t0022"))
        return 4

    monkeypatch.setattr(os, "getpriority", change_during_read)
    with pytest.raises(ManagerReadError, match="manager-process-changed"):
        process.read_process_defaults(manager)


@pytest.mark.parametrize("raw,expected", [(0, (2, 4)), (7, (2, 4)), (2 << 13 | 6, (2, 6))])
def test_ioprio_normalizes_kernel_none_like_systemd(
    monkeypatch: pytest.MonkeyPatch, raw: int, expected: tuple[int, int],
) -> None:
    class Syscall:
        restype: object = None

        def __call__(self, number: object, who: object, target: object) -> int:
            assert isinstance(number, ctypes.c_long) and number.value == 252
            assert isinstance(who, ctypes.c_int) and who.value == 1
            assert isinstance(target, ctypes.c_int) and target.value == 12345
            return raw

    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(ctypes, "sizeof", lambda value: 8)
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace(syscall=Syscall()))
    assert process._ioprio(12345) == expected


@pytest.mark.parametrize("raw", [-1, 2 << 13 | 8, 4 << 13])
def test_ioprio_errors_are_not_silently_substituted(
    monkeypatch: pytest.MonkeyPatch, raw: int,
) -> None:
    class Syscall:
        restype: object = None

        def __call__(self, *args: object) -> int:
            return raw

    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(ctypes, "sizeof", lambda value: 8)
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace(syscall=Syscall()))
    with pytest.raises(ManagerReadError):
        process._ioprio(12345)
