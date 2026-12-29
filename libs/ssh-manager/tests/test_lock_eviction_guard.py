"""Strictly typed tests for protected and ambiguous SSH target lock eviction refusal."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import ssh_manager.locks as locks_mod
from ssh_manager.locks import TargetBusyError, TargetLock


def _make(target: str, lock_dir: Path, *, op: str = "remote-cmd") -> TargetLock:
    return TargetLock(target, op=op, directory=lock_dir)


@pytest.mark.parametrize(
    ("payload", "expected_reason"),
    [
        ({"pid": 424242, "op": "session-host", "target": "cs-prot", "started_at": 100.0}, "protected"),
        ({"pid": "424242", "op": "session-host", "target": "cs-prot", "started_at": 100.0, "protected": True}, "protected"),
        ({"pid": 424242, "op": "session-host", "target": "cs-prot", "started_at": "bad-ts"}, "protected"),
        ({"pid": 424242, "op": "stdio", "target": "cs-prot", "started_at": 100.0, "protected": True}, "protected"),
        ({"pid": 424242, "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "", "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": None, "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "unknown", "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "shared-daemon", "target": "cs-prot", "started_at": 100.0}, "ambiguous"),
        ({"pid": 424242, "op": "stdio", "target": "cs-prot", "started_at": 100.0, "protected": "yes"}, "ambiguous"),
    ],
)
def test_force_refuses_protected_or_ambiguous_holders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_reason: str,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-prot", lock_dir)
    raw = json.dumps(payload)
    lock.path.write_text(raw, encoding="utf-8")
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=True)

    assert terminated == []
    assert lock.path.read_text(encoding="utf-8") == raw
    assert exc_info.value.force_refused is True
    assert exc_info.value.refusal_reason == expected_reason
    message = exc_info.value.user_message()
    assert "Refusing to evict" in message
    assert "re-run with --force" not in message


def test_numeric_string_pid_protected_holder_is_preserved_without_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-str-pid", lock_dir)
    raw = json.dumps({
        "pid": "424242",
        "op": "session-host",
        "target": "cs-str-pid",
        "started_at": 100.0,
        "protected": True,
    })
    lock.path.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=False)

    assert exc_info.value.holder.pid == 424242
    assert exc_info.value.refusal_reason == "protected"
    assert lock.path.read_text(encoding="utf-8") == raw


def test_stale_protected_session_host_is_reclaimed_when_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-dead-host", lock_dir)
    lock.path.write_text(
        json.dumps({"pid": 424242, "op": "session-host", "target": "cs-dead-host", "started_at": 100.0}),
        encoding="utf-8",
    )
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    lock.acquire(force=True)
    try:
        assert terminated == []
        holder = lock.read_holder()
        assert holder is not None and holder.pid == os.getpid() and holder.op == "remote-cmd"
    finally:
        lock.release()


def test_force_allows_legacy_exec_holder_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("container:demo", lock_dir, op="exec")
    lock.path.write_text(
        json.dumps({"pid": 424242, "op": "exec", "target": "container:demo", "started_at": 100.0}),
        encoding="utf-8",
    )
    terminated: list[int] = []
    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid == 424242 and not terminated)
    monkeypatch.setattr(locks_mod, "_terminate", lambda pid, **_kw: terminated.append(pid))

    lock.acquire(force=True)
    try:
        assert terminated == [424242]
        holder = lock.read_holder()
        assert holder is not None and holder.pid == os.getpid()
    finally:
        lock.release()


def test_force_does_not_unlink_protected_replacement_arriving_during_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-race", lock_dir)
    lock.path.write_text(
        json.dumps({"pid": 411111, "op": "stdio", "target": "cs-race", "started_at": 100.0}),
        encoding="utf-8",
    )
    replacement = json.dumps({
        "pid": 422222,
        "op": "session-host",
        "target": "cs-race",
        "started_at": 200.0,
        "protected": True,
    })
    terminated: list[int] = []

    def swap_during_terminate(pid: int, **_kw: Any) -> None:
        terminated.append(pid)
        lock.path.unlink()
        lock.path.write_text(replacement, encoding="utf-8")

    monkeypatch.setattr(locks_mod, "pid_alive", lambda pid: pid in (411111, 422222))
    monkeypatch.setattr(locks_mod, "_terminate", swap_during_terminate)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=True)

    assert terminated == [411111]
    assert exc_info.value.holder.pid == 422222
    assert exc_info.value.force_refused is True
    assert lock.path.read_text(encoding="utf-8") == replacement


def test_guard_serializes_stale_validation_against_protected_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = _make("cs-stale-race", lock_dir)
    lock.path.write_text(
        json.dumps({"pid": 411111, "op": "stdio", "target": "cs-stale-race", "started_at": 100.0}),
        encoding="utf-8",
    )
    replacement = json.dumps({
        "pid": 422222,
        "op": "session-host",
        "target": "cs-stale-race",
        "started_at": 200.0,
        "protected": True,
    })
    swapped = False

    def alive_with_race(pid: int) -> bool:
        nonlocal swapped
        if pid == 411111 and not swapped:
            swapped = True
            lock.path.unlink()
            lock.path.write_text(replacement, encoding="utf-8")
            return False
        return pid == 422222

    monkeypatch.setattr(locks_mod, "pid_alive", alive_with_race)

    with pytest.raises(TargetBusyError) as exc_info:
        lock.acquire(force=True)

    assert exc_info.value.holder.pid == 422222
    assert exc_info.value.force_refused is True
    assert lock.path.read_text(encoding="utf-8") == replacement


def test_session_host_acquire_writes_protected_flag(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    lock = _make("cs-bridge", lock_dir, op="session-host")
    lock.acquire()
    try:
        data = json.loads(lock.path.read_text(encoding="utf-8"))
        assert data["op"] == "session-host"
        assert data["protected"] is True
    finally:
        lock.release()
