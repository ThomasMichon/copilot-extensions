"""Bounded accounting progress for one oversized SQLite session (#17136)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tarfile
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from agent_logger import analytics, analytics_io, usage_ledger, usage_sqlite
from agent_logger.config import Config, load_config
from agent_logger.sessions import SessionRef
from agent_logger.sync import engine
from agent_logger.sync.publication_directory import PublicationDirectory
from agent_logger.usage_capture import capture_usage
from agent_logger.usage_feature_evidence import enrich_features
from agent_logger.usage_ledger import (
    ARTIFACT,
    MAX_BYTES,
    MAX_RECORDS,
    SCHEMA,
    SHARD_SCHEMA,
    UsageEvidenceError,
    is_usage_evidence_member,
    load_session_evidence_from_reader,
    merge_session_evidence_pages,
    usage_evidence_shard_number,
)
from agent_logger.usage_sqlite import (
    UsageReadError,
    UsageRowLimitError,
    iter_sqlite_session_usage_pages,
    read_sqlite_usage,
)


def _create_session(source: Path, sid: str, *, include_transcript_usage: bool = False) -> Path:
    session = source / "session-state" / sid
    session.mkdir(parents=True, exist_ok=True)
    lines: list[str] = [
        json.dumps(
            {
                "id": "start-1",
                "type": "session.start",
                "timestamp": "2026-01-01T00:00:00Z",
                "data": {"sessionId": sid},
            }
        )
    ]
    if include_transcript_usage:
        lines.append(
            json.dumps(
                {
                    "id": "u-ev-1",
                    "type": "session.usage_record",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "data": {
                        "usage": {
                            "model": "model-a",
                            "inputTokens": 100,
                            "outputTokens": 20,
                            "apiCallId": "transcript-call-1",
                            "accounting": {
                                "sourceSessionId": sid,
                                "sequence": 1,
                                "usageId": "transcript-u-1",
                            },
                        }
                    },
                }
            )
        )
    (session / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return session


def _create_distinct_store(source: Path, sid: str, row_count: int, *, start_idx: int = 0) -> Path:
    db_path = source / "session-store.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS assistant_usage_events ("
            "session_id TEXT, created_at TEXT, model TEXT, api_call_id TEXT, "
            "turn_index INTEGER, input_tokens INTEGER, output_tokens INTEGER)"
        )
        rows = [
            (
                sid,
                f"2026-01-01T{(i // 3600) % 24:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                "model-a",
                f"call-{i:06d}",
                i,
                10,
                3,
            )
            for i in range(start_idx, start_idx + row_count)
        ]
        db.executemany("INSERT INTO assistant_usage_events VALUES (?,?,?,?,?,?,?)", rows)
    return db_path


def _cfg(tmp_path: Path, *, essential: bool = False) -> Config:
    data = load_config(home=tmp_path / "home", include_repo=False).as_dict()
    data["sync"]["source"] = str(tmp_path / "source")
    data["sync"]["targets"]["local"]["path"] = str(tmp_path / "dest")
    data["sync"]["compact"] = {"enabled": False}
    data["sync"]["process_logs"] = {"enabled": False}
    if essential:
        data["sync"]["session_files"] = "essential"
    data["machine"] = {"name": "synthetic"}
    return Config(data, tmp_path / "home")


def test_single_oversized_session_above_per_read_and_artifact_caps_end_to_end(
    tmp_path: Path,
) -> None:
    """Validate 42,500 distinct store rows in one session with unchanged 20,000 caps."""
    row_count = 42_500
    assert row_count > MAX_RECORDS * 2

    cfg = _cfg(tmp_path, essential=True)
    sid = "oversized-1"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    db_path = _create_distinct_store(cfg.sync_source, sid, row_count)

    # Confirm the single-read safety cap is NOT widened.
    with pytest.raises(UsageRowLimitError, match="row budget"):
        read_sqlite_usage(db_path, {sid})

    # Scheduled capture makes bounded progress and produces a sharded v2 manifest.
    result = capture_usage(cfg.sync_source, None)
    assert result.complete
    assert result.updated == 1
    assert result.failures == ()
    assert result.row_budget_exceeded_count == 0

    manifest_path = session / ARTIFACT
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == SCHEMA
    assert manifest["version"] == 2
    assert manifest["session_id"] == sid
    assert manifest["record_count"] == row_count
    assert "records" not in manifest
    assert len(manifest["shards"]) == 3
    assert [entry["record_count"] for entry in manifest["shards"]] == [20_000, 20_000, 2_500]
    for idx, entry in enumerate(manifest["shards"], start=1):
        shard_path = session / entry["name"]
        assert shard_path.is_file()
        assert usage_evidence_shard_number(entry["name"]) == idx
        shard_bytes = shard_path.read_bytes()
        assert len(shard_bytes) == entry["bytes"] <= MAX_BYTES
        assert hashlib.sha256(shard_bytes).hexdigest() == entry["sha256"]
        shard_doc = json.loads(shard_bytes)
        assert shard_doc["schema"] == SHARD_SCHEMA
        assert shard_doc["version"] == 1
        assert shard_doc["shard_index"] == idx
        assert shard_doc["shard_count"] == 3
        assert len(shard_doc["records"]) == entry["record_count"] <= MAX_RECORDS

    # Re-running capture is a no-op (no double-counting, mtime preserved).
    mtime_before = manifest_path.stat().st_mtime_ns
    rerun = capture_usage(cfg.sync_source, None)
    assert rerun.complete
    assert rerun.updated == 0
    assert manifest_path.stat().st_mtime_ns == mtime_before

    # Sync (with session_files: essential) publishes manifest and all shards.
    assert engine.run_sync(cfg) == 0
    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    assert (published / ARTIFACT).read_bytes() == manifest_path.read_bytes()
    for entry in manifest["shards"]:
        assert (published / entry["name"]).read_bytes() == (session / entry["name"]).read_bytes()

    # Downstream reader 1: live analytics (no double-counting, no silent omission).
    live_ref = SessionRef(id=sid, kind="live", path=session, store=session.parent)
    live_stats = analytics.analyze_session(live_ref, machine="synthetic")
    assert live_stats is not None
    assert live_stats["accounting_source"] == "usage-evidence"
    assert live_stats["usage"]["by_model"]["model-a"]["calls"] == row_count
    assert live_stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == row_count * 10
    assert live_stats["usage"]["by_model"]["model-a"]["output_tokens"] == row_count * 3

    # Downstream reader 2: ZIP archive analytics.
    zip_path = tmp_path / "archives" / f"{sid}.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for child in sorted(session.iterdir()):
            zf.write(child, arcname=child.name)
    zip_ref = SessionRef(id=sid, kind="archive", path=zip_path, store=zip_path.parent)
    zip_stats = analytics.analyze_session(zip_ref, machine="synthetic")
    assert zip_stats is not None
    assert zip_stats["accounting_source"] == "usage-evidence"
    assert zip_stats["usage"]["by_model"]["model-a"]["calls"] == row_count
    assert zip_stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == row_count * 10

    # Downstream reader 3: TAR.GZ archive analytics (both staged and streaming paths).
    tar_path = tmp_path / "archives" / f"{sid}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for child in sorted(session.iterdir()):
            tf.add(child, arcname=child.name)
    tar_ref = SessionRef(id=sid, kind="archive", path=tar_path, store=tar_path.parent)
    tar_stats = analytics.analyze_session(tar_ref, machine="synthetic")
    assert tar_stats is not None
    assert tar_stats["accounting_source"] == "usage-evidence"
    assert tar_stats["usage"]["by_model"]["model-a"]["calls"] == row_count
    assert tar_stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == row_count * 10

    # Downstream reader 4: feature enrichment joins records from sharded v2 evidence.
    features = {
        "session_id": sid,
        "calls": [
            {
                "api_call_id": "call-042499",
                "model": None,
                "input_tokens": None,
                "output_tokens": None,
            }
        ],
        "warnings": ["unknown-model"],
    }
    enriched = enrich_features(features, live_ref)
    assert enriched["calls"][0]["model"] == "model-a"
    assert enriched["calls"][0]["input_tokens"] == 10
    assert enriched["calls"][0]["output_tokens"] == 3
    assert enriched["evidence_join"]["paired_calls_by_source"] == {"session-store": 1}

    # Incremental update adds 250 new rows, updates shards cleanly, and retires stale shards.
    old_shard_names = {entry["name"] for entry in manifest["shards"]}
    _create_distinct_store(cfg.sync_source, sid, 250, start_idx=row_count)
    updated = capture_usage(cfg.sync_source, None)
    assert updated.complete
    assert updated.updated == 1
    new_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert new_manifest["record_count"] == row_count + 250
    new_shard_names = {entry["name"] for entry in new_manifest["shards"]}
    on_disk_shards = {
        p.name for p in session.iterdir() if usage_evidence_shard_number(p.name) is not None
    }
    assert on_disk_shards == new_shard_names
    assert old_shard_names - new_shard_names  # at least one old shard retired cleanly


def test_paged_sqlite_reader_preserves_single_snapshot_and_rejects_file_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "session-store.db"
    with closing(sqlite3.connect(db_path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute(
            "CREATE TABLE assistant_usage_events "
            "(session_id TEXT, created_at TEXT, model TEXT, api_call_id TEXT, input_tokens INTEGER)"
        )
        writer.executemany(
            "INSERT INTO assistant_usage_events VALUES (?,?,?,?,?)",
            [("s1", "2026-01-01T00:00:00Z", "m", f"c-{i}", 10) for i in range(5)],
        )
        writer.commit()

        # Concurrent writer inserts rows after page 1; the pinned read transaction must NOT see them.
        pages = iter_sqlite_session_usage_pages(db_path, "s1", max_rows=2, max_pages=10)
        p1 = next(pages)
        assert len(p1) == 2
        writer.execute(
            "INSERT INTO assistant_usage_events VALUES (?,?,?,?,?)",
            ("s1", "2026-01-01T00:00:09Z", "m", "c-late", 99),
        )
        writer.commit()
        rest = list(pages)
        all_ids = [r["values"]["api_call_id"] for page in (p1, *rest) for r in page]
        assert all_ids == [f"c-{i}" for i in range(5)]

    # File identity change between pages is rejected fail-closed (cross-platform).
    swap_db = tmp_path / "swap.db"
    with closing(sqlite3.connect(swap_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE assistant_usage_events "
            "(session_id TEXT, created_at TEXT, model TEXT, api_call_id TEXT, input_tokens INTEGER)"
        )
        conn.executemany(
            "INSERT INTO assistant_usage_events VALUES (?,?,?,?,?)",
            [("s1", "2026-01-01T00:00:00Z", "m", f"c-{i}", 10) for i in range(5)],
        )
    real_pin = usage_sqlite._pin_file
    simulate_swap = False

    def swapped_pin(directory: Any, name: str, handles: Any, *, required: bool = False) -> Any:
        info = real_pin(directory, name, handles, required=required)
        if simulate_swap and name == swap_db.name and info is not None:
            return None
        return info

    monkeypatch.setattr(usage_sqlite, "_pin_file", swapped_pin)
    gen = iter_sqlite_session_usage_pages(swap_db, "s1", max_rows=2, max_pages=10)
    first = next(gen)
    assert len(first) == 2
    simulate_swap = True
    with pytest.raises(UsageReadError, match="changed|identity"):
        next(gen)


def test_paged_sqlite_reader_rejects_without_rowid_table(tmp_path: Path) -> None:
    db_path = tmp_path / "without-rowid.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "CREATE TABLE assistant_usage_events ("
            "session_id TEXT NOT NULL, created_at TEXT NOT NULL, model TEXT NOT NULL, "
            "PRIMARY KEY (session_id, created_at)) WITHOUT ROWID"
        )
        conn.execute("INSERT INTO assistant_usage_events VALUES ('s1', '2026-01-01T00:00:00Z', 'm')")
    with pytest.raises(UsageRowLimitError, match="cannot be paged by rowid"):
        list(iter_sqlite_session_usage_pages(db_path, "s1", max_rows=1, max_pages=5))


def test_interrupted_sharded_write_preserves_last_good_manifest_and_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 4)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 4 * usage_ledger.MAX_SHARDS)
    session = _create_session(tmp_path, "s1")

    def _rec(idx: int, tokens: int = 10) -> dict[str, Any]:
        return {
            "source": "session-store",
            "session_id": "s1",
            "values": {
                "created_at": f"2026-01-01T00:00:{idx:02d}Z",
                "model": "model-a",
                "api_call_id": f"call-{idx}",
                "input_tokens": tokens,
            },
        }

    coverage = {"session-store": "captured", "transcript": "captured"}
    assert merge_session_evidence_pages(session, "s1", [[_rec(i) for i in range(6)]], coverage=coverage)
    good_manifest_bytes = (session / ARTIFACT).read_bytes()
    good_manifest = json.loads(good_manifest_bytes)
    assert good_manifest["version"] == 2
    good_shards = {
        entry["name"]: (session / entry["name"]).read_bytes()
        for entry in good_manifest["shards"]
    }

    # Case 1: Mid-stream error on page 2 leaves last-good untouched.
    def failing_pages() -> Iterator[list[dict[str, Any]]]:
        yield [_rec(i) for i in range(6)]
        raise UsageReadError("simulated mid-snapshot failure")

    with pytest.raises(UsageReadError, match="simulated"):
        merge_session_evidence_pages(session, "s1", failing_pages(), coverage=coverage)
    assert (session / ARTIFACT).read_bytes() == good_manifest_bytes
    for name, raw in good_shards.items():
        assert (session / name).read_bytes() == raw

    # Case 2: Manifest atomic replace failure rolls back newly staged shards and preserves last-good.
    real_replace = PublicationDirectory.replace

    def fail_manifest_replace(self: PublicationDirectory, src: str, dst: str) -> None:
        if dst == ARTIFACT:
            raise OSError("simulated interruption before manifest commit")
        real_replace(self, src, dst)

    monkeypatch.setattr(PublicationDirectory, "replace", fail_manifest_replace)
    with pytest.raises(OSError, match="simulated interruption"):
        merge_session_evidence_pages(
            session, "s1", [[_rec(i) for i in range(10)]], coverage=coverage
        )
    assert (session / ARTIFACT).read_bytes() == good_manifest_bytes
    on_disk = {p.name: p.read_bytes() for p in session.iterdir() if is_usage_evidence_member(p.name)}
    assert on_disk == {ARTIFACT: good_manifest_bytes, **good_shards}


def test_sharded_reader_rejects_missing_tampered_and_duplicate_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 3)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 3 * usage_ledger.MAX_SHARDS)
    session = _create_session(tmp_path, "s1")
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": "s1",
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"call-{i}",
                "input_tokens": 5,
            },
        }
        for i in range(6)
    ]
    assert merge_session_evidence_pages(session, "s1", [records], coverage=coverage)
    manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    shard2_name = manifest["shards"][1]["name"]
    shard2_path = session / shard2_name
    shard2_orig = shard2_path.read_bytes()

    ref = SessionRef(id="s1", kind="live", path=session, store=session.parent)

    # Tampered shard fails closed (never silently omitted).
    shard2_path.write_bytes(shard2_orig.replace(b'"input_tokens": 5', b'"input_tokens": 9', 1))
    with pytest.raises(UsageEvidenceError, match="integrity mismatch"):
        analytics_io.read_usage_evidence_fallback(ref)

    # Missing shard fails closed.
    shard2_path.unlink()
    with pytest.raises(UsageEvidenceError, match="shard is missing"):
        analytics_io.read_usage_evidence_fallback(ref)

    # Duplicate record key across shards fails closed.
    shard1_doc = json.loads((session / manifest["shards"][0]["name"]).read_text(encoding="utf-8"))
    dup_shard2 = dict(shard1_doc, shard_index=2, shard_count=2)
    dup_bytes = (json.dumps(dup_shard2, sort_keys=True, indent=2) + "\n").encode("utf-8")
    dup_sha = hashlib.sha256(dup_bytes).hexdigest()
    dup_name = usage_ledger.usage_evidence_shard_name(2, dup_sha)
    (session / dup_name).write_bytes(dup_bytes)
    manifest["shards"][1] = {
        "name": dup_name,
        "record_count": len(dup_shard2["records"]),
        "sha256": dup_sha,
        "bytes": len(dup_bytes),
    }
    (session / ARTIFACT).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(UsageEvidenceError, match="duplicate accounting record across shards"):
        load_session_evidence_from_reader(
            "s1",
            lambda name, limit: (session / name).read_bytes() if (session / name).is_file() else None,
        )


def test_sharding_splits_by_byte_budget_even_below_record_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage_ledger, "MAX_BYTES", 4096)
    session = _create_session(tmp_path, "s1")
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": "s1",
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "m" * 200,
                "api_call_id": f"call-{i:04d}",
                "input_tokens": 10,
            },
        }
        for i in range(15)
    ]
    assert merge_session_evidence_pages(session, "s1", [records], coverage=coverage)
    manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    assert manifest["version"] == 2
    assert len(manifest["shards"]) >= 2
    assert manifest["record_count"] == 15
    for entry in manifest["shards"]:
        assert entry["bytes"] <= 4096
        assert (session / entry["name"]).stat().st_size == entry["bytes"]
