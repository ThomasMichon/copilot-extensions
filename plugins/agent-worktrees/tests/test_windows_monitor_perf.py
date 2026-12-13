"""Focused regression tests for Windows status-monitor I/O and process-table hot paths."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import locks, reclaim, record_cache


def test_list_yaml_entries_populates_direntry_stat_on_windows_regular_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Windows NTFS scan populates stat_result from DirEntry without extra os.stat for regular files."""
    regular = tmp_path / "wt-a.yaml"
    regular.write_text("worktree_id: wt-a\n", encoding="utf-8")

    monkeypatch.setattr(record_cache, "_is_windows", lambda: True)
    entries = dict(record_cache.list_yaml_entries(tmp_path))

    assert regular in entries
    st_regular = entries[regular]
    assert st_regular is not None
    real_st = os.stat(regular)
    assert (st_regular.st_mtime_ns, st_regular.st_size) == (real_st.st_mtime_ns, real_st.st_size)


def test_list_yaml_entries_leaves_windows_symlink_stat_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Symlinks stay None on Windows so cached_load follows the symlink target via path.stat()."""
    target = tmp_path / "target.txt"
    target.write_text("worktree_id: wt-b\n", encoding="utf-8")
    link = tmp_path / "wt-link.yaml"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this host")

    monkeypatch.setattr(record_cache, "_is_windows", lambda: True)
    entries = dict(record_cache.list_yaml_entries(tmp_path))
    assert link in entries
    assert entries[link] is None


def test_process_table_windows_prefers_single_syscall_nt_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_process_table_windows delegates to locks.windows_process_table() when available."""
    expected: dict[int, dict[str, Any]] = {
        42: {"ppid": 1, "name": "python.exe", "start_time": "134415981100806063"},
    }
    monkeypatch.setattr(locks, "windows_process_table", lambda: expected)
    assert reclaim._process_table_windows() == expected


def test_windows_process_table_parses_linked_entries_retries_length_mismatch_and_handles_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """windows_process_table() handles STATUS_INFO_LENGTH_MISMATCH retry, multi-entry parsing, and failure."""
    monkeypatch.setattr(locks, "_WIN_NT_QUERY", None)
    monkeypatch.setattr(locks, "_WIN_NT_STRUCTS", None)
    monkeypatch.setattr(locks, "_WIN_NT_BUF_SIZE", 128)

    calls: list[int] = []

    class _FakeNtQuery:
        argtypes: list[Any] = []
        restype: Any = None

        def __call__(self, info_class: int, buf: Any, size: int, needed_ptr: Any) -> int:
            assert info_class == 5
            calls.append(size)
            info_cls, struct_size = locks._WIN_NT_STRUCTS  # type: ignore[misc]
            name1 = "Python.EXE".encode("utf-16-le")
            name2 = "C:\\Tools\\psmux.exe".encode("utf-16-le")
            stride1 = ((struct_size + len(name1) + 7) // 8) * 8
            total_needed = stride1 + struct_size + len(name2)
            needed_ptr._obj.value = total_needed
            if size < total_needed:
                return 0xC0000004
            base_addr = ctypes.addressof(buf)
            e1 = info_cls.from_buffer(buf, 0)
            e1.next = stride1
            e1.created = 134415981100806063
            e1.pid = 42
            e1.ppid = 10
            e1.image.length = len(name1)
            e1.image.maximum_length = len(name1)
            e1.image.buffer = base_addr + struct_size
            ctypes.memmove(base_addr + struct_size, name1, len(name1))

            e2 = info_cls.from_buffer(buf, stride1)
            e2.next = 0
            e2.created = 0
            e2.pid = 99
            e2.ppid = 42
            e2.image.length = len(name2)
            e2.image.maximum_length = len(name2)
            e2.image.buffer = base_addr + stride1 + struct_size
            ctypes.memmove(base_addr + stride1 + struct_size, name2, len(name2))
            return 0

    class _FakeDll:
        def __init__(self, _name: str, **_kw: Any) -> None:
            self.NtQuerySystemInformation = _FakeNtQuery()

    monkeypatch.setattr(ctypes, "WinDLL", _FakeDll, raising=False)
    parsed = locks.windows_process_table()
    assert len(calls) == 2 and calls[1] > calls[0]
    assert parsed == {
        42: {"ppid": 10, "name": "python.exe", "start_time": "134415981100806063"},
        99: {"ppid": 42, "name": "psmux.exe", "start_time": None},
    }

    # Non-zero, non-length-mismatch status returns None so reclaim falls back cleanly.
    class _FailQuery:
        argtypes: list[Any] = []
        restype: Any = None

        def __call__(self, *_a: Any) -> int:
            return -1073741823  # STATUS_UNSUCCESSFUL

    class _FailDll:
        def __init__(self, _name: str, **_kw: Any) -> None:
            self.NtQuerySystemInformation = _FailQuery()

    monkeypatch.setattr(ctypes, "WinDLL", _FailDll, raising=False)
    assert locks.windows_process_table() is None
