"""Unit tests for standalone promoted_footprint_ledger locking and retry behavior."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import promoted_footprint_ledger as ledger
from agent_worktrees import promoted_footprint_overlay as pfo
from agent_worktrees import tracking


def _seed_ledger(suite_root: Path, settings_path: Path, value: dict[str, Any]) -> Path:
    path = ledger.ledger_path(suite_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "schema": ledger.LEDGER_SCHEMA,
            "version": ledger.LEDGER_VERSION,
            "entries": {
                ledger._normalize_key(settings_path): {
                    "marketplace": "copilot-extensions",
                    "value": value,
                },
            },
        }),
        encoding="utf-8",
    )
    return path


def test_read_retry_recovers_from_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "ledger.json"
    target.write_text('{"ok": true}', encoding="utf-8")
    real_read_text = Path.read_text
    attempts = 0
    sleeps: list[float] = []

    def flaky_read(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal attempts
        if self == target:
            attempts += 1
            if attempts < 3:
                raise PermissionError("transient sharing violation")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    assert ledger._read_text_with_replace_retry(target) == '{"ok": true}'
    assert attempts == 3
    assert sleeps == [ledger._READ_RETRY_SLEEP_SECONDS, ledger._READ_RETRY_SLEEP_SECONDS]


def test_read_retry_exhausts_all_five_attempts_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite"
    settings_path = tmp_path / "checkout" / ".github" / "copilot" / "settings.local.json"
    settings_path.parent.mkdir(parents=True)
    value = {"source": {"source": "directory", "path": str(tmp_path / "mp")}}
    ledger_file = _seed_ledger(suite_root, settings_path, value)

    attempts = 0
    sleeps: list[float] = []
    real_read_text = Path.read_text

    def always_denied(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal attempts
        if self == ledger_file:
            attempts += 1
            raise PermissionError("persistent sharing violation")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", always_denied)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    with pytest.raises(PermissionError, match="persistent sharing violation"):
        ledger._read_text_with_replace_retry(ledger_file)
    assert attempts == 5
    assert sleeps == [ledger._READ_RETRY_SLEEP_SECONDS] * 4

    # is_ledger_owned_marketplace catches PromotedFootprintOverlayError and fails closed.
    attempts = 0
    sleeps.clear()
    assert not ledger.is_ledger_owned_marketplace(
        settings_path,
        "copilot-extensions",
        value,
        suite_root=suite_root,
        lock_factory=lambda p: ledger._standalone_sidecar_lock(p, timeout=2.0),
    )
    assert attempts == 5
    assert sleeps == [ledger._READ_RETRY_SLEEP_SECONDS] * 4


def test_read_retry_returns_none_immediately_on_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "missing-ledger.json"
    attempts = 0
    sleeps: list[float] = []
    real_read_text = Path.read_text

    def missing_read(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal attempts
        if self == missing:
            attempts += 1
            raise FileNotFoundError("removed concurrently")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", missing_read)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    assert ledger._read_text_with_replace_retry(missing) is None
    assert attempts == 1
    assert sleeps == []


def test_standalone_sidecar_lock_coordinates_with_record_lock_replace_and_delete(
    tmp_path: Path,
) -> None:
    """Standalone reader and _RecordLock writer share the exact .lock sidecar."""
    suite_root = tmp_path / "suite"
    settings_path = tmp_path / "checkout" / ".github" / "copilot" / "settings.local.json"
    settings_path.parent.mkdir(parents=True)
    value_a = {"source": {"source": "directory", "path": str(tmp_path / "mp-a")}}
    value_b = {"source": {"source": "directory", "path": str(tmp_path / "mp-b")}}
    ledger_file = _seed_ledger(suite_root, settings_path, value_a)
    entry_key = ledger._normalize_key(settings_path)

    # 1. While writer holds tracking._RecordLock, standalone reader cannot enter and times out.
    writer_locked = threading.Event()
    release_writer = threading.Event()
    writer_errors: list[BaseException] = []

    def hold_record_lock() -> None:
        try:
            with tracking._RecordLock(ledger_file, timeout=5.0, require_sidecar=True):
                writer_locked.set()
                release_writer.wait(timeout=5.0)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            writer_errors.append(exc)

    t_writer = threading.Thread(target=hold_record_lock)
    t_writer.start()
    try:
        assert writer_locked.wait(timeout=5.0)
        with pytest.raises(TimeoutError):
            with ledger._standalone_sidecar_lock(ledger_file, timeout=0.15):
                pass
    finally:
        release_writer.set()
        t_writer.join(timeout=5.0)
    assert writer_errors == []

    # 2. While standalone reader holds _standalone_sidecar_lock, writer waits for release
    #    and then cleanly replaces and deletes the ledger without sharing violations.
    reader_locked = threading.Event()
    timeline: list[str] = []

    def hold_reader_lock() -> None:
        with ledger._standalone_sidecar_lock(ledger_file, timeout=5.0):
            assert ledger._load_ledger_unlocked(ledger_file)[entry_key]["value"] == value_a
            timeline.append("reader-acquired")
            reader_locked.set()
            time.sleep(0.2)
            timeline.append("reader-releasing")

    t_reader = threading.Thread(target=hold_reader_lock)
    t_reader.start()
    try:
        assert reader_locked.wait(timeout=5.0)
        with tracking._RecordLock(ledger_file, timeout=5.0, require_sidecar=True):
            timeline.append("writer-acquired")
            # Replace ledger entry while holding lock.
            pfo._write_ledger_unlocked(
                ledger_file,
                {entry_key: {"marketplace": "copilot-extensions", "value": value_b}},
            )
        assert timeline == ["reader-acquired", "reader-releasing", "writer-acquired"]
        assert ledger.is_ledger_owned_marketplace(
            settings_path,
            "copilot-extensions",
            value_b,
            suite_root=suite_root,
            lock_factory=lambda p: ledger._standalone_sidecar_lock(p, timeout=5.0),
        )
        # Empty write deletes ledger cleanly under the shared lock.
        with tracking._RecordLock(ledger_file, timeout=5.0, require_sidecar=True):
            pfo._write_ledger_unlocked(ledger_file, {})
        assert not ledger_file.exists()
    finally:
        t_reader.join(timeout=5.0)
