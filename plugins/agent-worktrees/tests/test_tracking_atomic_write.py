"""Durability of tracking-record writes across an unclean shutdown."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_worktrees import tracking


def _record_flushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, existing: bool,
) -> list[str]:
    path = tmp_path / "sys-demo.yaml"
    if existing:
        path.write_text("worktree_id: sys-demo\n", encoding="utf-8")
    events: list[str] = []
    real_fsync, real_replace = os.fsync, tracking._replace_with_retry

    def fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def replace(src: str, dst: str) -> None:
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(tracking, "_replace_with_retry", replace)
    tracking._atomic_write(path, "worktree_id: sys-demo\nkind: system\n")
    assert path.read_text(encoding="utf-8").endswith("kind: system\n")
    return events


def test_new_record_is_flushed_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _record_flushes(tmp_path, monkeypatch, existing=False) == ["fsync", "replace"]


@pytest.mark.skipif(os.name == "nt", reason="Windows flushes only new records")
def test_existing_record_is_flushed_before_replace_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _record_flushes(tmp_path, monkeypatch, existing=True) == ["fsync", "replace"]


@pytest.mark.skipif(os.name != "nt", reason="Windows-only flush policy")
def test_existing_record_rewrite_skips_flush_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _record_flushes(tmp_path, monkeypatch, existing=True) == ["replace"]


def test_failed_flush_closes_descriptor_and_removes_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "sys-demo.yaml"
    closed: list[int] = []
    real_close = os.close

    def fsync(fd: int) -> None:
        raise OSError(5, "I/O error")

    def close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "close", close)
    with pytest.raises(OSError):
        tracking._atomic_write(path, "worktree_id: sys-demo\n")
    assert len(closed) == 1
    assert not path.exists()
    assert not list(tmp_path.glob("*.tmp"))
