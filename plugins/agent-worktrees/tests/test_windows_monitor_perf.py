"""Focused regression tests for Windows status-monitor I/O and process-table hot paths."""

from __future__ import annotations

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
    target = tmp_path / "target.txt"
    target.write_text("worktree_id: wt-b\n", encoding="utf-8")
    link = tmp_path / "wt-link.yaml"
    link.symlink_to(target)

    monkeypatch.setattr(record_cache, "_is_windows", lambda: True)
    entries = dict(record_cache.list_yaml_entries(tmp_path))

    assert regular in entries
    st_regular = entries[regular]
    assert st_regular is not None
    real_st = os.stat(regular)
    assert (st_regular.st_mtime_ns, st_regular.st_size) == (real_st.st_mtime_ns, real_st.st_size)
    # Symlinks stay None so cached_load follows the symlink target via path.stat().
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
