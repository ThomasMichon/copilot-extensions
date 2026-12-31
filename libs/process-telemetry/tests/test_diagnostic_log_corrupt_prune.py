"""Regression tests proving corrupt rotated archives never latch DiagnosticLog._prune()."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from process_telemetry.diagnostic_logs import (
    CORRUPT_DIR_NAME,
    MAX_QUARANTINED_FILES,
    DiagnosticLog,
)


@contextmanager
def _noop_custody(_path: Path) -> Iterator[None]:
    yield


def _archive_name(component: str, stamp: datetime, index: int) -> str:
    return f"{component}.{stamp.strftime('%Y%m%dT%H%M%S%fZ')}-{index:032x}.jsonl"


def test_nul_corrupted_rotated_archives_are_quarantined_without_latching_error(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    stream = io.StringIO()
    log = DiagnosticLog(
        "daemon",
        tmp_path,
        service="agent-bridge",
        custody=_noop_custody,
        clock=lambda: now,
        initial_maintenance=False,
        diagnostic_stream=stream,
    )
    corrupt_archives = []
    for idx in range(4):
        path = tmp_path / _archive_name("daemon", now - timedelta(days=5), idx + 1)
        path.write_bytes(b"\x00" * 1024)
        corrupt_archives.append(path)

    expired_valid = tmp_path / _archive_name("daemon", now - timedelta(days=35), 99)
    expired_valid.write_text(
        json.dumps({"ts": (now - timedelta(days=35)).isoformat(), "message": "expired"}) + "\n",
        encoding="utf-8",
    )
    recent_valid = tmp_path / _archive_name("daemon", now - timedelta(days=1), 100)
    recent_valid.write_text(
        json.dumps({"ts": (now - timedelta(days=1)).isoformat(), "message": "recent"}) + "\n",
        encoding="utf-8",
    )

    log.maintain(force=True)
    assert log.last_error is None
    assert all(not p.exists() for p in corrupt_archives)
    assert not expired_valid.exists()
    assert recent_valid.exists()
    quarantined = sorted((tmp_path / CORRUPT_DIR_NAME).iterdir())
    assert [p.name for p in quarantined] == sorted(p.name for p in corrupt_archives)
    assert "quarantined corrupt daemon diagnostic archive" in stream.getvalue()

    # Subsequent maintenance remains completely healthy.
    log.maintain(force=True)
    assert log.last_error is None


def test_mixed_nul_and_valid_lines_are_cleaned_preserving_recent_records(tmp_path: Path) -> None:
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    log = DiagnosticLog(
        "daemon",
        tmp_path,
        service="agent-bridge",
        custody=_noop_custody,
        clock=lambda: now,
        initial_maintenance=False,
    )
    archive = tmp_path / _archive_name("daemon", now - timedelta(days=2), 1)
    archive.write_bytes(
        (json.dumps({"ts": (now - timedelta(days=35)).isoformat(), "message": "old"}) + "\n").encode()
        + b"\x00\x00\x00corrupt-tail\n"
        + (json.dumps({"ts": (now - timedelta(hours=2)).isoformat(), "message": "keep"}) + "\n").encode()
    )

    log.maintain(force=True)
    assert log.last_error is None
    lines = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    assert [row["message"] for row in lines] == ["keep"]


def test_quarantine_directory_is_bounded_and_expired_non_nul_corrupt_archive_quarantines(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    log = DiagnosticLog(
        "daemon",
        tmp_path,
        service="agent-bridge",
        custody=_noop_custody,
        clock=lambda: now,
        initial_maintenance=False,
        diagnostic_stream=io.StringIO(),
    )
    for idx in range(MAX_QUARANTINED_FILES + 4):
        path = tmp_path / _archive_name("daemon", now - timedelta(days=40), idx + 1)
        path.write_bytes(b"not-valid-json-at-all\n")

    log.maintain(force=True)
    assert log.last_error is None
    assert len(list((tmp_path / CORRUPT_DIR_NAME).iterdir())) == MAX_QUARANTINED_FILES
    assert log._files() == []


def test_active_file_non_nul_malformed_record_still_retained_and_degraded(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    log = DiagnosticLog(
        "daemon",
        tmp_path,
        service="agent-bridge",
        custody=_noop_custody,
        clock=lambda: now,
        initial_maintenance=False,
        diagnostic_stream=io.StringIO(),
    )
    log.path.write_bytes(b'{"ts":"not-a-clock","message":"retain evidence"}\n')

    log.maintain(force=True)
    assert log.last_error == "ValueError"
    assert b"retain evidence" in log.path.read_bytes()
