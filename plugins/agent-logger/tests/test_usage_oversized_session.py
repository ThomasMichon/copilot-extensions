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


def _cfg(
    tmp_path: Path, *, essential: bool = False, usage_capture_sharded: bool = True,
) -> Config:
    data = load_config(home=tmp_path / "home", include_repo=False).as_dict()
    data["sync"]["source"] = str(tmp_path / "source")
    data["sync"]["targets"]["local"]["path"] = str(tmp_path / "dest")
    data["sync"]["compact"] = {"enabled": False}
    data["sync"]["process_logs"] = {"enabled": False}
    data["sync"]["usage_capture_sharded"] = usage_capture_sharded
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
    result = capture_usage(cfg.sync_source, None, allow_sharded=True)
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
    rerun = capture_usage(cfg.sync_source, None, allow_sharded=True)
    assert rerun.complete
    assert rerun.updated == 0
    assert manifest_path.stat().st_mtime_ns == mtime_before

    # Sync (with session_files: essential) publishes manifest and all shards.
    cfg._data["sync"]["usage_capture"] = False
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

    # Downstream reader 3: TAR.GZ archive analytics.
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


def test_oversized_session_incremental_update_retires_stale_shards(tmp_path: Path) -> None:
    """Growing an above-cap session adds new rows without double-counting and retires old shards."""
    initial_rows = 21_000
    sid = "oversized-grow"
    session = _create_session(tmp_path, sid, include_transcript_usage=False)
    _create_distinct_store(tmp_path, sid, initial_rows)

    first = capture_usage(tmp_path, None, allow_sharded=True)
    assert first.complete
    assert first.updated == 1
    manifest_path = session / ARTIFACT
    old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert old_manifest["version"] == 2
    assert old_manifest["record_count"] == initial_rows
    old_shard_names = {entry["name"] for entry in old_manifest["shards"]}

    _create_distinct_store(tmp_path, sid, 250, start_idx=initial_rows)
    updated = capture_usage(tmp_path, None, allow_sharded=True)
    assert updated.complete
    assert updated.updated == 1
    new_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert new_manifest["record_count"] == initial_rows + 250
    new_shard_names = {entry["name"] for entry in new_manifest["shards"]}
    on_disk_shards = {
        p.name for p in session.iterdir() if usage_evidence_shard_number(p.name) is not None
    }
    assert on_disk_shards == new_shard_names
    assert old_shard_names - new_shard_names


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
    assert merge_session_evidence_pages(
        session, "s1", [[_rec(i) for i in range(6)]], coverage=coverage, allow_sharded=True,
    )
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
        merge_session_evidence_pages(
            session, "s1", failing_pages(), coverage=coverage, allow_sharded=True,
        )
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
            session, "s1", [[_rec(i) for i in range(10)]], coverage=coverage, allow_sharded=True,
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
    assert merge_session_evidence_pages(
        session, "s1", [records], coverage=coverage, allow_sharded=True,
    )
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
    assert merge_session_evidence_pages(
        session, "s1", [records], coverage=coverage, allow_sharded=True,
    )
    manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    assert manifest["version"] == 2
    assert len(manifest["shards"]) >= 2
    assert manifest["record_count"] == 15
    for entry in manifest["shards"]:
        assert entry["bytes"] <= 4096
        assert (session / entry["name"]).stat().st_size == entry["bytes"]


def test_post_rename_manifest_fsync_failure_retains_installed_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5027813255: post-rename dir-fsync failure must not delete live shards."""
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 4)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 4 * usage_ledger.MAX_SHARDS)
    session = _create_session(tmp_path, "s1")
    coverage = {"session-store": "captured", "transcript": "captured"}

    def _rec(idx: int) -> dict[str, Any]:
        return {
            "source": "session-store",
            "session_id": "s1",
            "values": {
                "created_at": f"2026-01-01T00:00:{idx:02d}Z",
                "model": "model-a",
                "api_call_id": f"call-{idx}",
                "input_tokens": 10,
            },
        }

    assert merge_session_evidence_pages(
        session, "s1", [[_rec(i) for i in range(6)]], coverage=coverage, allow_sharded=True,
    )
    real_replace = PublicationDirectory.replace

    def replace_then_fail(self: PublicationDirectory, src: str, dst: str) -> None:
        real_replace(self, src, dst)
        if dst == ARTIFACT:
            raise OSError("simulated post-rename directory fsync failure")

    monkeypatch.setattr(PublicationDirectory, "replace", replace_then_fail)
    with pytest.raises(OSError, match="post-rename"):
        merge_session_evidence_pages(
            session, "s1", [[_rec(i) for i in range(10)]], coverage=coverage, allow_sharded=True,
        )

    # Installed new manifest and EVERY shard it references remain intact and readable.
    records, _, _ = load_session_evidence_from_reader(
        "s1",
        lambda name, limit: (session / name).read_bytes() if (session / name).is_file() else None,
    )
    assert len(records) == 10


def test_paged_sqlite_reader_handles_shadowed_rowid_duplicates_and_rejects_fully_shadowed(
    tmp_path: Path,
) -> None:
    """Finding 5027813304: declared rowid with duplicates across pages must not skip rows."""
    shadow_db = tmp_path / "shadow-rowid.db"
    with closing(sqlite3.connect(shadow_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE assistant_usage_events ("
            "rowid INTEGER, session_id TEXT, created_at TEXT, model TEXT, api_call_id TEXT)"
        )
        # All 5 rows have duplicate declared rowid=1 across a max_rows=2 page boundary.
        conn.executemany(
            "INSERT INTO assistant_usage_events VALUES (?,?,?,?,?)",
            [(1, "s1", "2026-01-01T00:00:00Z", "m", f"dup-{i}") for i in range(5)],
        )
    pages = list(iter_sqlite_session_usage_pages(shadow_db, "s1", max_rows=2, max_pages=10))
    assert [len(p) for p in pages] == [2, 2, 1]
    assert [r["values"]["api_call_id"] for p in pages for r in p] == [f"dup-{i}" for i in range(5)]

    all_shadow_db = tmp_path / "all-shadowed.db"
    with closing(sqlite3.connect(all_shadow_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE assistant_usage_events ("
            "rowid INTEGER, _rowid_ INTEGER, oid INTEGER, "
            "session_id TEXT, created_at TEXT, model TEXT)"
        )
        conn.execute(
            "INSERT INTO assistant_usage_events VALUES (1, 1, 1, 's1', '2026-01-01T00:00:00Z', 'm')"
        )
    with pytest.raises(UsageRowLimitError, match="shadowed"):
        list(iter_sqlite_session_usage_pages(all_shadow_db, "s1", max_rows=1, max_pages=5))


def test_targz_sharded_evidence_reads_do_not_re_decompress_per_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5027813336: 4-shard TAR.GZ reads must batch shards in one archive traversal."""
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 3)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 3 * usage_ledger.MAX_SHARDS)
    sid = "tar-batched"
    session = _create_session(tmp_path / "src", sid, include_transcript_usage=False)
    (session / "workspace.yaml").write_text("id: tar-batched\n", encoding="utf-8")
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"call-{i:02d}",
                "input_tokens": 10,
                "output_tokens": 2,
            },
        }
        for i in range(12)
    ]
    assert merge_session_evidence_pages(
        session, sid, [records], coverage=coverage, allow_sharded=True,
    )
    manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    assert len(manifest["shards"]) == 4

    archive_dir = tmp_path / "archives"
    archive_dir.mkdir(parents=True)
    tar_path = archive_dir / f"{sid}.tar.gz"
    # Place events.jsonl first + workspace.yaml sidecar so analytics uses the fast streaming path.
    (archive_dir / f"{sid}.workspace.yaml").write_text("id: tar-batched\n", encoding="utf-8")
    ordered_members = [
        "events.jsonl",
        "workspace.yaml",
        ARTIFACT,
        *[entry["name"] for entry in manifest["shards"]],
    ]
    with tarfile.open(tar_path, "w:gz") as tf:
        for name in ordered_members:
            tf.add(session / name, arcname=name)

    tar_ref = SessionRef(id=sid, kind="archive", path=tar_path, store=archive_dir)
    real_tar_open = tarfile.open
    open_count = 0

    def counting_tar_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal open_count
        open_count += 1
        return real_tar_open(*args, **kwargs)

    monkeypatch.setattr(tarfile, "open", counting_tar_open)

    # 1. Analytics fast streaming path: 1 peek + 1 single stream pass capturing manifest & all shards (<= 2).
    stats = analytics.analyze_session(tar_ref, machine="synthetic")
    assert stats is not None
    assert stats["accounting_source"] == "usage-evidence"
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 12
    assert open_count <= 2, f"expected single-pass TAR read (<=2 opens), observed {open_count}"

    # 2. Feature enrichment: exactly 1 TAR open for manifest + all 4 shards.
    open_count = 0
    features = {
        "session_id": sid,
        "calls": [
            {"api_call_id": "call-11", "model": None, "input_tokens": None, "output_tokens": None}
        ],
        "warnings": ["unknown-model"],
    }
    enriched = enrich_features(features, tar_ref)
    assert enriched["calls"][0]["input_tokens"] == 10
    assert open_count == 1, f"expected 1 TAR open for all shards, observed {open_count}"


@pytest.mark.parametrize("codec", ["zip", "targz"])
def test_redacted_sharded_evidence_stays_readable_across_sync_and_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codec: str,
) -> None:
    """Finding 5027813201: secret redaction rebuilds shard names/digests in sync & compaction."""
    from agent_logger.sync import protected_archive, protection

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)

    data = _cfg(tmp_path, essential=True).as_dict()
    data["sync"]["redact_secrets"] = True
    cfg = Config(data, tmp_path / "home")
    sid = f"redact-{codec}"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    (session / "workspace.yaml").write_text(f"id: {sid}\n", encoding="utf-8")

    # Build a synthetic secret-shaped string without embedding a static literal.
    fake_secret = "ghp_" + "AbCdEf0123456789" * 2 + "XyZw"
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": fake_secret if i == 0 else f"call-{i}",
                "input_tokens": 10,
                "output_tokens": 4,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        session, sid, [records], coverage=coverage, allow_sharded=True,
    )
    src_manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    assert src_manifest["version"] == 2
    assert len(src_manifest["shards"]) == 2

    # 1. Protected transfer (sync with redact_secrets=true, session_files=essential).
    cfg._data["sync"]["usage_capture"] = False  # preserve synthetic 2-record-cap sharded fixture
    assert engine.run_sync(cfg) == 0
    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    pub_manifest = json.loads((published / ARTIFACT).read_text(encoding="utf-8"))
    assert pub_manifest["version"] == 2
    assert pub_manifest["record_count"] == 4
    # Secret-containing shard got redacted and renamed with its updated sha256.
    pub_text = (published / ARTIFACT).read_text(encoding="utf-8")
    for entry in pub_manifest["shards"]:
        pub_text += (published / entry["name"]).read_text(encoding="utf-8")
    assert fake_secret not in pub_text
    assert "[REDACTED]" in pub_text
    assert {e["name"] for e in pub_manifest["shards"]} != {
        e["name"] for e in src_manifest["shards"]
    }

    pub_ref = SessionRef(id=sid, kind="live", path=published, store=published.parent)
    pub_stats = analytics.analyze_session(pub_ref, machine="synthetic")
    assert pub_stats is not None
    assert pub_stats["accounting_source"] == "usage-evidence"
    assert pub_stats["usage"]["by_model"]["model-a"]["calls"] == 4
    assert pub_stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == 40

    # Doctor confirms zero unprotected destination copies.
    from agent_logger.sync.targets import build_target

    target = build_target(cfg.sync_target, cfg.target_options(cfg.sync_target))
    target.protection = cfg.sync_protection
    target.doctor_machine = "synthetic"
    doc = target.doctor()
    prot_rows = [row for row in doc.checks if row[0] == "session protection"]
    assert prot_rows and "no destination copies outside these settings found" in prot_rows[0][2]

    # 2. Protected compaction (zip & targz) redacts shards + manifest consistently.
    settings = protection.ProtectionSettings(redact_secrets=True, session_files="essential")
    arc_store = tmp_path / f"arc-{codec}"
    arc_ref = protected_archive.archive_protected_session(
        session, arc_store, codec=codec, protection=settings,
    )
    assert protected_archive.archive_covers_live_essential(arc_ref, session, settings)
    arc_stats = analytics.analyze_session(arc_ref, machine="synthetic")
    assert arc_stats is not None
    assert arc_stats["accounting_source"] == "usage-evidence"
    assert arc_stats["usage"]["by_model"]["model-a"]["calls"] == 4
    assert arc_stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == 40
    # Verify raw secret never entered the archive.
    for raw_member in analytics_io.read_usage_evidence_fallback(arc_ref):
        assert fake_secret not in json.dumps(raw_member)


def test_paged_sqlite_reader_resets_deadline_on_generator_resumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028043582: caller delay while suspended must not trigger post-yield timeout."""
    db_path = tmp_path / "resume-deadline.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "CREATE TABLE assistant_usage_events "
            "(session_id TEXT, created_at TEXT, model TEXT, api_call_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO assistant_usage_events VALUES (?,?,?,?)",
            [("s1", "2026-01-01T00:00:00Z", "m", f"c-{i}") for i in range(3)],
        )

    import time as time_mod

    clock = 100.0
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock)
    gen = iter_sqlite_session_usage_pages(db_path, "s1", max_rows=2, timeout=5.0, max_pages=10)
    page1 = next(gen)
    assert len(page1) == 2
    clock += 100.0  # Simulate slow caller work while generator is suspended.
    page2 = next(gen)
    assert len(page2) == 1
    clock += 100.0  # Simulate slow caller work after short final page before exhaustion.
    assert list(gen) == []


def test_redacted_push_preserves_prior_manifest_on_pre_rename_failure_and_reuses_unchanged_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings 5028043476 & 5028043539: atomic manifest replace + receipt-backed bundle reuse."""
    from agent_logger.sync import protection
    from agent_logger.sync.targets import filesystem as fs_mod
    from agent_logger.sync.targets import protected_publication

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)

    data = _cfg(tmp_path, essential=True).as_dict()
    data["sync"]["redact_secrets"] = True
    data["sync"]["usage_capture"] = False
    cfg = Config(data, tmp_path / "home")
    sid = "reuse-atomic"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    (session / "workspace.yaml").write_text(f"id: {sid}\n", encoding="utf-8")

    fake_secret = "ghp_" + "AbCdEf0123456789" * 2 + "XyZw"
    coverage = {"session-store": "captured", "transcript": "captured"}

    def _make_records(n: int) -> list[dict[str, Any]]:
        return [
            {
                "source": "session-store",
                "session_id": sid,
                "values": {
                    "created_at": f"2026-01-01T00:00:{i:02d}Z",
                    "model": "model-a",
                    "api_call_id": fake_secret if i == 0 else f"call-{i}",
                    "input_tokens": 10,
                    "output_tokens": 2,
                },
            }
            for i in range(n)
        ]

    assert merge_session_evidence_pages(
        session, sid, [_make_records(4)], coverage=coverage, allow_sharded=True,
    )
    assert engine.run_sync(cfg) == 0

    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    prior_manifest_bytes = (published / ARTIFACT).read_bytes()
    prior_manifest = json.loads(prior_manifest_bytes)
    prior_shards = {
        e["name"]: (published / e["name"]).read_bytes() for e in prior_manifest["shards"]
    }

    # 1. Transcript-only change reuses unchanged v2 evidence bundle without re-redacting shards.
    with (session / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {"id": "ev-2", "type": "assistant.message", "timestamp": "2026-01-01T00:01:00Z"}
            )
            + "\n"
        )
    from agent_logger.sync import usage_evidence_protection

    bundle_calls = 0
    orig_bundle = usage_evidence_protection.redact_sharded_evidence_bundle

    def spy_bundle(*args: Any, **kwargs: Any) -> Any:
        nonlocal bundle_calls
        bundle_calls += 1
        return orig_bundle(*args, **kwargs)

    evidence_transforms: list[str] = []
    orig_transform = protection.transform_file

    def spy_transform(member: str, *args: Any, **kwargs: Any) -> Any:
        if is_usage_evidence_member(member):
            evidence_transforms.append(member)
        return orig_transform(member, *args, **kwargs)

    monkeypatch.setattr(protected_publication, "redact_sharded_evidence_bundle", spy_bundle)
    monkeypatch.setattr(protection, "transform_file", spy_transform)
    assert engine.run_sync(cfg) == 0
    assert bundle_calls == 0
    assert evidence_transforms == []
    assert (published / ARTIFACT).read_bytes() == prior_manifest_bytes

    # 2. Pre-rename replacement failure on updated evidence leaves prior manifest + shards intact.
    monkeypatch.undo()
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    assert merge_session_evidence_pages(
        session, sid, [_make_records(6)], coverage=coverage, allow_sharded=True,
    )

    real_durable_replace = fs_mod._durable_replace

    def fail_manifest_replace(src: Path, dst: Path) -> None:
        if dst.name == ARTIFACT:
            raise OSError("simulated pre-rename manifest replacement failure")
        real_durable_replace(src, dst)

    monkeypatch.setattr(fs_mod, "_durable_replace", fail_manifest_replace)
    assert engine.run_sync(cfg) != 0

    # Prior published manifest and all its shards remain intact and readable.
    assert (published / ARTIFACT).read_bytes() == prior_manifest_bytes
    for name, raw in prior_shards.items():
        assert (published / name).read_bytes() == raw
    pub_ref = SessionRef(id=sid, kind="live", path=published, store=published.parent)
    pub_stats = analytics.analyze_session(pub_ref, machine="synthetic")
    assert pub_stats is not None
    assert pub_stats["usage"]["by_model"]["model-a"]["calls"] == 4


def test_paged_sqlite_reader_skips_generated_rowid_alias_with_duplicates(tmp_path: Path) -> None:
    """Finding 5028199836: PRAGMA table_xinfo detects generated _rowid_ columns."""
    db_path = tmp_path / "generated-rowid.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "CREATE TABLE assistant_usage_events ("
            "session_id TEXT, created_at TEXT, model TEXT, api_call_id TEXT, "
            "turn_index INTEGER, "
            "_rowid_ INTEGER GENERATED ALWAYS AS (min(turn_index, 2)) VIRTUAL)"
        )
        conn.executemany(
            "INSERT INTO assistant_usage_events "
            "(session_id, created_at, model, api_call_id, turn_index) VALUES (?,?,?,?,?)",
            [("s1", "2026-01-01T00:00:00Z", "m", f"gen-{i}", i) for i in range(1, 5)],
        )
    pages = list(iter_sqlite_session_usage_pages(db_path, "s1", max_rows=2, max_pages=10))
    assert [len(p) for p in pages] == [2, 2]
    assert [r["values"]["api_call_id"] for p in pages for r in p] == [f"gen-{i}" for i in range(1, 5)]


def test_rotated_head_first_targz_with_workspace_sidecar_reads_sharded_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028199860: rotated head-first TAR staging forwards v2 shards before cleanup."""
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    sid = "rot-head-first"
    src_dir = tmp_path / "src" / sid
    src_dir.mkdir(parents=True)
    # Rotated journal: head links to events.1.jsonl, neither carries transcript usage.
    (src_dir / "events.1.jsonl").write_text(
        json.dumps({"id": "e0", "type": "session.start", "timestamp": "2026-01-01T00:00:00Z", "data": {"sessionId": sid}}) + "\n",
        encoding="utf-8",
    )
    (src_dir / "events.jsonl").write_text(
        json.dumps({"type": "journal.link", "previous": "events.1.jsonl"}) + "\n"
        + json.dumps({"id": "e1", "type": "assistant.message", "timestamp": "2026-01-01T00:00:05Z"}) + "\n",
        encoding="utf-8",
    )
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"rot-{i}",
                "input_tokens": 10,
                "output_tokens": 3,
            },
        }
        for i in range(5)
    ]
    assert merge_session_evidence_pages(
        src_dir, sid, [records], coverage=coverage, allow_sharded=True,
    )
    manifest = json.loads((src_dir / ARTIFACT).read_text(encoding="utf-8"))
    assert len(manifest["shards"]) == 3

    arc_dir = tmp_path / "arc"
    arc_dir.mkdir()
    (arc_dir / f"{sid}.workspace.yaml").write_text(f"id: {sid}\n", encoding="utf-8")
    tar_path = arc_dir / f"{sid}.tar.gz"
    # Head-first TAR so _tar_needs_staging_fast returns False and iter_events_lines falls back on rotation.
    with tarfile.open(tar_path, "w:gz") as tf:
        for name in ("events.jsonl", "events.1.jsonl", ARTIFACT, *[e["name"] for e in manifest["shards"]]):
            tf.add(src_dir / name, arcname=name)

    ref = SessionRef(id=sid, kind="archive", path=tar_path, store=arc_dir)
    stats = analytics.analyze_session(ref, machine="synthetic")
    assert stats is not None
    assert stats["accounting_source"] == "usage-evidence"
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 5
    assert stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == 50


def test_analytics_daily_fingerprint_invalidates_on_live_and_sidecar_shard_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028199708: live and adjacent archive shard tampering/deletion invalidates cache."""
    from agent_logger import analytics_daily

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    sid = "fp-shard"
    session = _create_session(tmp_path / "live", sid, include_transcript_usage=False)
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"fp-{i}",
                "input_tokens": 10,
                "output_tokens": 2,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        session, sid, [records], coverage=coverage, allow_sharded=True,
    )
    manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    shard2_name = manifest["shards"][1]["name"]
    shard2_path = session / shard2_name
    shard2_orig = shard2_path.read_bytes()

    live_ref = SessionRef(id=sid, kind="live", path=session, store=session.parent)
    fp_initial = analytics_daily._session_fingerprint(live_ref)
    assert fp_initial is not None and shard2_name in fp_initial

    # Tampering with shard2 changes fingerprint (cache miss -> integrity check fires).
    shard2_path.write_bytes(shard2_orig.replace(b'"input_tokens": 10', b'"input_tokens": 99', 1))
    fp_tampered = analytics_daily._session_fingerprint(live_ref)
    assert fp_tampered != fp_initial

    # Deleting shard2 changes fingerprint too.
    shard2_path.unlink()
    fp_deleted = analytics_daily._session_fingerprint(live_ref)
    assert fp_deleted != fp_initial and fp_deleted != fp_tampered

    # Adjacent archive sidecar shards also participate in archive fingerprint.
    arc_dir = tmp_path / "arc"
    arc_dir.mkdir()
    zip_path = arc_dir / f"{sid}.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(session / "events.jsonl", arcname="events.jsonl")
    (arc_dir / f"{sid}.{ARTIFACT}").write_bytes((session / ARTIFACT).read_bytes())
    (arc_dir / f"{sid}.{manifest['shards'][0]['name']}").write_bytes(
        (session / manifest["shards"][0]["name"]).read_bytes()
    )
    adj_shard2 = arc_dir / f"{sid}.{shard2_name}"
    adj_shard2.write_bytes(shard2_orig)

    arc_ref = SessionRef(id=sid, kind="archive", path=zip_path, store=arc_dir)
    arc_fp_initial = analytics_daily._session_fingerprint(arc_ref)
    assert arc_fp_initial is not None and shard2_name in arc_fp_initial
    adj_shard2.unlink()
    assert analytics_daily._session_fingerprint(arc_ref) != arc_fp_initial


@pytest.mark.parametrize("essential", [False, True])
def test_unredacted_sync_publishes_shards_first_and_preserves_prior_on_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, essential: bool,
) -> None:
    """Finding 5028199776: non-redacting sync publishes shards first and keeps prior on error."""
    from agent_logger.sync.targets import filesystem as fs_mod

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    cfg = _cfg(tmp_path, essential=essential)
    cfg._data["sync"]["usage_capture"] = False
    sid = f"unredacted-{'ess' if essential else 'all'}"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    coverage = {"session-store": "captured", "transcript": "captured"}

    def _recs(n: int) -> list[dict[str, Any]]:
        return [
            {
                "source": "session-store",
                "session_id": sid,
                "values": {
                    "created_at": f"2026-01-01T00:00:{i:02d}Z",
                    "model": "model-a",
                    "api_call_id": f"u-{i}",
                    "input_tokens": 10,
                    "output_tokens": 2,
                },
            }
            for i in range(n)
        ]

    assert merge_session_evidence_pages(
        session, sid, [_recs(4)], coverage=coverage, allow_sharded=True,
    )
    assert engine.run_sync(cfg) == 0

    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    prior_manifest_bytes = (published / ARTIFACT).read_bytes()
    prior_manifest = json.loads(prior_manifest_bytes)
    prior_shards = {
        e["name"]: (published / e["name"]).read_bytes() for e in prior_manifest["shards"]
    }

    # Update to 6 records (3 shards) and fail when replacing the 3rd shard (also bump mtime on a shared shard).
    assert merge_session_evidence_pages(
        session, sid, [_recs(6)], coverage=coverage, allow_sharded=True,
    )
    new_manifest = json.loads((session / ARTIFACT).read_text(encoding="utf-8"))
    failing_shard = new_manifest["shards"][-1]["name"]
    shared_shards = set(prior_shards) & {e["name"] for e in new_manifest["shards"]}
    for shared_name in shared_shards:
        # Bump source mtime on shared shard to confirm rollback never deletes pre-existing shards.
        st = (session / shared_name).stat()
        import os as _os
        _os.utime(session / shared_name, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    real_replace = fs_mod._durable_replace

    def fail_on_last_shard(src: Path, dst: Path) -> None:
        if dst.name == failing_shard:
            raise OSError("simulated mid-bundle shard replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(fs_mod, "_durable_replace", fail_on_last_shard)
    assert engine.run_sync(cfg) != 0

    # Prior manifest and its shards (including shared shard) remain completely intact and readable.
    assert (published / ARTIFACT).read_bytes() == prior_manifest_bytes
    for name, raw in prior_shards.items():
        assert (published / name).read_bytes() == raw
    pub_ref = SessionRef(id=sid, kind="live", path=published, store=published.parent)
    stats = analytics.analyze_session(pub_ref, machine="synthetic")
    assert stats is not None
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 4


def test_unredacted_sync_replaces_newer_same_size_different_manifest_before_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028315441: same-size newer-mtime destination manifest must be replaced before cleanup."""
    import os as _os

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    cfg = _cfg(tmp_path, essential=False)
    cfg._data["sync"]["usage_capture"] = False
    sid = "same-size-newer"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    coverage = {"session-store": "captured", "transcript": "captured"}

    def _make(prefix: str) -> list[dict[str, Any]]:
        return [
            {
                "source": "session-store",
                "session_id": sid,
                "values": {
                    "created_at": f"2026-01-01T00:00:{i:02d}Z",
                    "model": "model-a",
                    "api_call_id": f"{prefix}-{i:02d}",
                    "input_tokens": 10,
                    "output_tokens": 2,
                },
            }
            for i in range(4)
        ]

    # Seed destination with bundle A, then make destination manifest NEWER than source bundle B
    # while keeping the exact same byte length.
    assert merge_session_evidence_pages(
        session, sid, [_make("aaa")], coverage=coverage, allow_sharded=True,
    )
    assert engine.run_sync(cfg) == 0
    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    dst_manifest = published / ARTIFACT
    st_a = dst_manifest.stat()

    # Replace source with distinct bundle B of identical byte size and older mtime.
    for child in list(session.iterdir()):
        if is_usage_evidence_member(child.name):
            child.unlink()
    assert merge_session_evidence_pages(
        session, sid, [_make("bbb")], coverage=coverage, allow_sharded=True,
    )
    src_manifest = session / ARTIFACT
    assert src_manifest.stat().st_size == st_a.st_size
    _os.utime(dst_manifest, ns=(st_a.st_atime_ns, src_manifest.stat().st_mtime_ns + 10_000_000_000))

    assert engine.run_sync(cfg) == 0
    assert dst_manifest.read_bytes() == src_manifest.read_bytes()
    pub_ref = SessionRef(id=sid, kind="live", path=published, store=published.parent)
    stats = analytics.analyze_session(pub_ref, machine="synthetic")
    assert stats is not None
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 4


def test_compile_daily_analytics_indexes_archive_store_shards_once_per_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028315495: archive fingerprinting must scan each store once, not O(N^2)."""
    from agent_logger import analytics_daily

    state_root = tmp_path / "state"
    (state_root / "session-state").mkdir(parents=True)
    arc_dir = state_root / "archived"
    arc_dir.mkdir(parents=True)
    for idx in range(5):
        sid = f"arc-{idx}"
        with zipfile.ZipFile(arc_dir / f"{sid}.zip", "w") as zf:
            zf.writestr(
                "events.jsonl",
                json.dumps(
                    {
                        "id": f"s-{idx}",
                        "type": "session.start",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "data": {"sessionId": sid},
                    }
                )
                + "\n",
            )

    out_dir = tmp_path / "out"
    # Cold compile warms the cache.
    analytics_daily.compile_daily_analytics(
        state_root=state_root, out_dir=out_dir, machine="synthetic",
    )

    index_calls = 0
    real_index = analytics_daily._index_archive_store_shards

    def counting_index(store: Path) -> dict[str, list[tuple[int, str, str]]]:
        nonlocal index_calls
        index_calls += 1
        return real_index(store)

    monkeypatch.setattr(analytics_daily, "_index_archive_store_shards", counting_index)
    res = analytics_daily.compile_daily_analytics(
        state_root=state_root, out_dir=out_dir, machine="synthetic",
    )
    assert res["cache_hits"] == 5
    assert index_calls == 1


@pytest.mark.parametrize("essential", [False, True])
@pytest.mark.parametrize("sharded", [False, True])
def test_transcript_only_push_skips_unchanged_v1_and_v2_evidence_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, essential: bool, sharded: bool,
) -> None:
    """Finding 5028315532: transcript-only push must not reread/decode unchanged v1 or v2 shards."""
    from agent_logger.sync import usage_evidence_protection

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2 if sharded else 20)
    monkeypatch.setattr(
        usage_ledger,
        "MAX_SESSION_RECORDS",
        (2 if sharded else 20) * usage_ledger.MAX_SHARDS,
    )
    cfg = _cfg(tmp_path, essential=essential)
    cfg._data["sync"]["usage_capture"] = False
    sid = f"skip-{'v2' if sharded else 'v1'}-{'ess' if essential else 'all'}"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"c-{i}",
                "input_tokens": 10,
                "output_tokens": 2,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        session, sid, [records], coverage=coverage, allow_sharded=True,
    )
    assert engine.run_sync(cfg) == 0

    # Append transcript-only event; unchanged evidence shards must not be decoded.
    with (session / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {"id": "ev-2", "type": "assistant.message", "timestamp": "2026-01-01T00:01:00Z"}
            )
            + "\n"
        )

    shard_loads = 0
    real_load = usage_ledger.load_sharded_evidence_manifest

    def spy_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal shard_loads
        shard_loads += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(usage_evidence_protection, "load_sharded_evidence_manifest", spy_load)
    assert engine.run_sync(cfg) == 0
    assert shard_loads == 0


def test_unredacted_sync_repairs_same_size_newer_tampered_dest_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028469072: same-size newer-mtime tampered destination shard must be repaired."""
    import os as _os

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    cfg = _cfg(tmp_path, essential=False)
    cfg._data["sync"]["usage_capture"] = False
    sid = "tampered-dest-shard"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"c-{i}",
                "input_tokens": 10,
                "output_tokens": 2,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        session, sid, [records], coverage=coverage, allow_sharded=True,
    )
    assert engine.run_sync(cfg) == 0

    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    pub_manifest = json.loads((published / ARTIFACT).read_text(encoding="utf-8"))
    shard_name = pub_manifest["shards"][0]["name"]
    dst_shard = published / shard_name
    orig_bytes = dst_shard.read_bytes()
    tampered = orig_bytes.replace(b'"input_tokens": 10', b'"input_tokens": 99', 1)
    assert len(tampered) == len(orig_bytes)
    dst_shard.write_bytes(tampered)
    st = dst_shard.stat()
    _os.utime(dst_shard, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))

    # Append transcript-only change and push; sync must detect the revision change and repair the shard.
    with (session / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {"id": "ev-2", "type": "assistant.message", "timestamp": "2026-01-01T00:01:00Z"}
            )
            + "\n"
        )
    assert engine.run_sync(cfg) == 0
    assert dst_shard.read_bytes() == orig_bytes
    pub_ref = SessionRef(id=sid, kind="live", path=published, store=published.parent)
    stats = analytics.analyze_session(pub_ref, machine="synthetic")
    assert stats is not None
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 4
    assert stats["usage"]["by_model"]["model-a"]["input_tokens_total"] == 40


def test_redacted_same_size_same_mtime_post_rename_failure_retains_new_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5028469006: post-rename fsync failure with same (size, mtime) keeps new shards."""
    import os as _os
    from agent_logger.sync.targets import filesystem as fs_mod

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    data = _cfg(tmp_path, essential=True).as_dict()
    data["sync"]["redact_secrets"] = True
    data["sync"]["usage_capture"] = False
    cfg = Config(data, tmp_path / "home")
    sid = "same-size-mtime-post"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    (session / "workspace.yaml").write_text(f"id: {sid}\n", encoding="utf-8")
    fake_secret = "ghp_" + "AbCdEf0123456789" * 2 + "XyZw"
    coverage = {"session-store": "captured", "transcript": "captured"}

    def _make(tag: str) -> list[dict[str, Any]]:
        return [
            {
                "source": "session-store",
                "session_id": sid,
                "values": {
                    "created_at": f"2026-01-01T00:00:{i:02d}Z",
                    "model": "model-a",
                    "api_call_id": fake_secret if i == 0 else f"{tag}-{i:02d}",
                    "input_tokens": 10,
                    "output_tokens": 2,
                },
            }
            for i in range(4)
        ]

    assert merge_session_evidence_pages(
        session, sid, [_make("aaa")], coverage=coverage, allow_sharded=True,
    )
    assert engine.run_sync(cfg) == 0
    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    st_prior_src = (session / ARTIFACT).stat()

    # Replace source with distinct same-size bundle B carrying the EXACT same source mtime_ns.
    for child in list(session.iterdir()):
        if is_usage_evidence_member(child.name):
            child.unlink()
    assert merge_session_evidence_pages(
        session, sid, [_make("bbb")], coverage=coverage, allow_sharded=True,
    )
    assert (session / ARTIFACT).stat().st_size == st_prior_src.st_size
    _os.utime(session / ARTIFACT, ns=(st_prior_src.st_atime_ns, st_prior_src.st_mtime_ns))

    real_replace = fs_mod._durable_replace

    def replace_then_fail_post_rename(src: Path, dst: Path) -> None:
        real_replace(src, dst)
        if dst.name == ARTIFACT:
            raise OSError("simulated post-rename directory fsync failure")

    monkeypatch.setattr(fs_mod, "_durable_replace", replace_then_fail_post_rename)
    assert engine.run_sync(cfg) != 0

    # Newly installed manifest and its shards must remain intact and readable!
    pub_ref = SessionRef(id=sid, kind="live", path=published, store=published.parent)
    stats = analytics.analyze_session(pub_ref, machine="synthetic")
    assert stats is not None
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 4


def test_analytics_daily_shard_fingerprint_handles_session_id_with_usage_evidence_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session IDs containing '.usage-evidence.' still index and invalidate adjacent shards."""
    from agent_logger import analytics_daily

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    sid = "s.usage-evidence.branch"
    corpus = tmp_path / "corpus"
    arc_dir = corpus / "mach1" / "archived"
    arc_dir.mkdir(parents=True)
    src_session = _create_session(tmp_path / "src", sid, include_transcript_usage=False)
    (src_session / "workspace.yaml").write_text(f"id: {sid}\n", encoding="utf-8")
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"call-{i:02d}",
                "input_tokens": 25,
                "output_tokens": 5,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        src_session, sid, [records], coverage=coverage, allow_sharded=True,
    )
    manifest = json.loads((src_session / ARTIFACT).read_text(encoding="utf-8"))
    shard2_name = manifest["shards"][1]["name"]

    tar_path = arc_dir / f"{sid}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for child in sorted(src_session.iterdir(), key=lambda p: p.name):
            if child.is_file():
                tf.add(child, arcname=child.name)
    for member in ("workspace.yaml", ARTIFACT, *(e["name"] for e in manifest["shards"])):
        (arc_dir / f"{sid}.{member}").write_bytes((src_session / member).read_bytes())

    out_dir = tmp_path / "out"
    fleet_day = out_dir / "daily" / "2026-01-01" / "fleet.json"
    first = analytics_daily.compile_daily_analytics(
        corpus_root=corpus, out_dir=out_dir, use_cache=True,
    )
    assert first["errors"] == []
    assert first["cache_misses"] == 1
    assert json.loads(fleet_day.read_text(encoding="utf-8"))["by_model"]["model-a"]["calls"] == 4

    # Second run is a clean cache hit.
    second = analytics_daily.compile_daily_analytics(
        corpus_root=corpus, out_dir=out_dir, use_cache=True,
    )
    assert second["cache_hits"] == 1
    assert second["cache_misses"] == 0

    # Tampering with an adjacent shard must invalidate the cached fingerprint (not serve stale totals).
    adj_shard2 = arc_dir / f"{sid}.{shard2_name}"
    orig_shard2 = adj_shard2.read_bytes()
    adj_shard2.write_bytes(b'{"tampered": true}\n')
    third = analytics_daily.compile_daily_analytics(
        corpus_root=corpus, out_dir=out_dir, use_cache=True,
    )
    assert third["cache_hits"] == 0
    assert third["errors"]

    # Restoring the shard recovers clean totals and re-warms the cache.
    adj_shard2.write_bytes(orig_shard2)
    restored = analytics_daily.compile_daily_analytics(
        corpus_root=corpus, out_dir=out_dir, use_cache=True,
    )
    assert restored["errors"] == []
    assert json.loads(fleet_day.read_text(encoding="utf-8"))["by_model"]["model-a"]["calls"] == 4

    # Deleting the referenced adjacent shard also invalidates the cache (fail-closed, not stale).
    adj_shard2.unlink()
    fourth = analytics_daily.compile_daily_analytics(
        corpus_root=corpus, out_dir=out_dir, use_cache=True,
    )
    assert fourth["cache_hits"] == 0
    assert any(shard2_name in err for err in fourth["errors"])


def test_corpus_audit_and_normalize_check_adjacent_evidence_shards_before_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corpus audit/normalize verify canonical adjacent shards and catch pre-retirement changes."""
    import os as _os
    import time as _time
    from agent_logger.corpus_audit import audit_corpus
    from agent_logger.corpus_normalize import normalize_corpus

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    sid = "s.usage-evidence.retire"
    corpus = tmp_path / "corpus"
    machine_root = corpus / "mach1"
    live_dir = _create_session(machine_root, sid, include_transcript_usage=False)
    (live_dir / "workspace.yaml").write_text(f"id: {sid}\n", encoding="utf-8")
    coverage = {"session-store": "captured", "transcript": "captured"}
    records = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"call-{i:02d}",
                "input_tokens": 15,
                "output_tokens": 5,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        live_dir, sid, [records], coverage=coverage, allow_sharded=True,
    )
    manifest = json.loads((live_dir / ARTIFACT).read_text(encoding="utf-8"))
    shard1_name = manifest["shards"][0]["name"]
    shard2_name = manifest["shards"][1]["name"]

    arc_dir = machine_root / "archived"
    arc_dir.mkdir(parents=True)
    tar_path = arc_dir / f"{sid}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for child in sorted(live_dir.iterdir(), key=lambda p: p.name):
            if child.is_file():
                tf.add(child, arcname=child.name)

    def _age_all() -> None:
        old = _time.time() - 72 * 3600.0
        for p in [*live_dir.iterdir(), live_dir, *arc_dir.iterdir(), arc_dir]:
            _os.utime(p, (old, old))

    # 1. Manifest-only adjacent v2 sidecar (missing referenced shards) blocks retirement in audit and apply.
    (arc_dir / f"{sid}.{ARTIFACT}").write_bytes((live_dir / ARTIFACT).read_bytes())
    _age_all()
    report_missing_shards = audit_corpus(corpus, min_settle_hours=24.0, writers_quiesced=True)
    assert any(
        f["kind"] == "live_archive_overlap_divergent"
        and f["details"].get("reason") == "archive_sidecar_disagreement"
        and shard1_name in f["details"].get("mismatched_sidecars", [])
        and shard2_name in f["details"].get("mismatched_sidecars", [])
        for f in report_missing_shards["findings"]
        if f["session_id"] == sid
    )
    journal_path = tmp_path / "norm-journal.jsonl"
    res_missing = normalize_corpus(
        corpus,
        apply=True,
        actions=["retire_identical_live_overlap"],
        min_settle_hours=24.0,
        writers_quiesced=True,
        journal_path=journal_path,
    )
    assert res_missing["outcome_counts"].get("applied", 0) == 0
    assert live_dir.is_dir()

    # 2. Matching adjacent manifest + DIVERGENT adjacent shard blocks retirement in audit and apply.
    (arc_dir / f"{sid}.{shard1_name}").write_bytes((live_dir / shard1_name).read_bytes())
    (arc_dir / f"{sid}.{shard2_name}").write_bytes(b'{"divergent": true}\n')
    _age_all()

    report_div = audit_corpus(corpus, min_settle_hours=24.0, writers_quiesced=True)
    div_findings = [f for f in report_div["findings"] if f["session_id"] == sid]
    assert any(
        f["kind"] == "live_archive_overlap_divergent"
        and f["details"].get("reason") == "archive_sidecar_disagreement"
        and shard2_name in f["details"].get("mismatched_sidecars", [])
        for f in div_findings
    )
    res_div = normalize_corpus(
        corpus,
        apply=True,
        actions=["retire_identical_live_overlap"],
        min_settle_hours=24.0,
        writers_quiesced=True,
        journal_path=journal_path,
    )
    assert res_div["outcome_counts"].get("applied", 0) == 0
    assert live_dir.is_dir()

    # 2. Matching manifest + matching shards + extra unreferenced adjacent shard also blocks retirement.
    (arc_dir / f"{sid}.{shard2_name}").write_bytes((live_dir / shard2_name).read_bytes())
    extra_shard = "usage-evidence.3.0123456789abcdef.json"
    (arc_dir / f"{sid}.{extra_shard}").write_bytes(b'{"extra": true}\n')
    _age_all()
    report_extra = audit_corpus(corpus, min_settle_hours=24.0, writers_quiesced=True)
    assert any(
        f["kind"] == "live_archive_overlap_divergent"
        and extra_shard in f["details"].get("mismatched_sidecars", [])
        for f in report_extra["findings"]
        if f["session_id"] == sid
    )
    (arc_dir / f"{sid}.{extra_shard}").unlink()
    _age_all()

    # 3. Concurrent adjacent shard creation during on_before_retire aborts retirement.
    def _inject_concurrent_shard(action: str, _target: Path) -> None:
        if action == "retire_identical_live_overlap":
            (arc_dir / f"{sid}.{extra_shard}").write_bytes(b'{"late": true}\n')

    res_race = normalize_corpus(
        corpus,
        apply=True,
        actions=["retire_identical_live_overlap"],
        min_settle_hours=24.0,
        writers_quiesced=True,
        journal_path=journal_path,
        on_before_retire=_inject_concurrent_shard,
    )
    assert res_race["outcome_counts"].get("skipped_source_changed", 0) == 1
    assert live_dir.is_dir()
    (arc_dir / f"{sid}.{extra_shard}").unlink()
    _age_all()

    # 4. With all adjacent shards matching and unchanged, retirement succeeds and records shards.
    res_ok = normalize_corpus(
        corpus,
        apply=True,
        actions=["retire_identical_live_overlap"],
        min_settle_hours=24.0,
        writers_quiesced=True,
        journal_path=journal_path,
    )
    assert res_ok["outcome_counts"].get("applied", 0) == 1
    assert not live_dir.exists()
    applied = [op for op in res_ok["operations"] if op["outcome"] == "applied"]
    assert f"{sid}.{shard1_name}" in applied[0]["details"]["verified_sidecars"]
    assert f"{sid}.{shard2_name}" in applied[0]["details"]["verified_sidecars"]


def test_sharded_v2_rollout_gate_default_off_upgrade_and_rollback(
    tmp_path: Path,
) -> None:
    """v2 emission is gated by sync.usage_capture_sharded (default False) with clean upgrade/rollback."""
    default_cfg = load_config(home=tmp_path / "default-home", include_repo=False)
    assert default_cfg.as_dict()["sync"]["usage_capture_sharded"] is False

    # Seed a normal session (10 rows -> v1) with default sync.usage_capture_sharded=False.
    cfg_off = _cfg(tmp_path, essential=True, usage_capture_sharded=False)
    sid = "rollout-gated"
    session = _create_session(cfg_off.sync_source, sid, include_transcript_usage=False)
    _create_distinct_store(cfg_off.sync_source, sid, 10)
    assert engine.run_sync(cfg_off) == 0
    v1_bytes = (session / ARTIFACT).read_bytes()
    assert json.loads(v1_bytes)["version"] == 1

    # Grow past 20,000 rows while usage_capture_sharded=False: fail closed, preserve v1 intact,
    # never emit a v2 manifest or shard that older readers/transfers cannot consume.
    _create_distinct_store(cfg_off.sync_source, sid, 20_050, start_idx=10)
    assert engine.run_sync(cfg_off) == 1
    assert (session / ARTIFACT).read_bytes() == v1_bytes
    assert [p.name for p in session.iterdir() if usage_evidence_shard_number(p.name) is not None] == []

    # Non-boolean sync.usage_capture_sharded is rejected fail-closed.
    bad_data = cfg_off.as_dict()
    bad_data["sync"]["usage_capture_sharded"] = "yes"
    with pytest.raises(ValueError, match="sync.usage_capture_sharded must be a boolean"):
        engine.run_sync(Config(bad_data, tmp_path / "home"))

    # Upgrade: enabling sync.usage_capture_sharded=True cleanly upgrades v1 -> v2 sharded manifest
    # preserving all prior v1 + new records and syncing shards under session_files: essential.
    cfg_on = _cfg(tmp_path, essential=True, usage_capture_sharded=True)
    assert engine.run_sync(cfg_on) == 0
    v2_bytes = (session / ARTIFACT).read_bytes()
    v2_doc = json.loads(v2_bytes)
    assert v2_doc["version"] == 2
    assert v2_doc["record_count"] == 20_060
    v2_shards = {e["name"]: (session / e["name"]).read_bytes() for e in v2_doc["shards"]}
    published = tmp_path / "dest" / "synthetic" / "session-state" / sid
    for name, raw in v2_shards.items():
        assert (published / name).read_bytes() == raw

    # Rollback: disabling sync.usage_capture_sharded=False after v2 exists fails closed on
    # oversized recapture while leaving the existing v2 manifest and all shards byte-identical.
    _create_distinct_store(cfg_off.sync_source, sid, 50, start_idx=20_060)
    assert engine.run_sync(cfg_off) == 1
    assert (session / ARTIFACT).read_bytes() == v2_bytes
    for name, raw in v2_shards.items():
        assert (session / name).read_bytes() == raw
    # Upgraded readers continue reading the preserved v2 bundle cleanly after rollback.
    ref = SessionRef(id=sid, kind="live", path=session, store=session.parent)
    stats = analytics.analyze_session(ref, machine="synthetic")
    assert stats is not None
    assert stats["usage"]["by_model"]["model-a"]["calls"] == 20_060


@pytest.mark.parametrize("bad_key", [None, 12345, "", "not-a-sha256"])
def test_sharded_reader_rejects_missing_or_non_canonical_observation_key(
    tmp_path: Path, bad_key: Any,
) -> None:
    """Checksummed shards containing keyless or non-canonical keys must fail closed."""
    sid = "keyless-shard"
    session = _create_session(tmp_path, sid, include_transcript_usage=False)
    rec: dict[str, Any] = {
        "source": "session-store",
        "values": {
            "created_at": "2026-01-01T00:00:00Z",
            "model": "model-a",
            "api_call_id": "call-dup",
            "input_tokens": 50,
            "output_tokens": 10,
        },
        "multiplicity": 1,
    }
    if bad_key is not None:
        rec["key"] = bad_key
    shard_payload = {
        "schema": SHARD_SCHEMA,
        "version": 1,
        "session_id": sid,
        "shard_index": 1,
        "shard_count": 1,
        "records": [rec],
    }
    shard_bytes = (json.dumps(shard_payload, sort_keys=True) + "\n").encode("utf-8")
    shard_sha = hashlib.sha256(shard_bytes).hexdigest()
    shard_name = usage_ledger.usage_evidence_shard_name(1, shard_sha)
    (session / shard_name).write_bytes(shard_bytes)
    manifest = {
        "schema": SCHEMA,
        "version": 2,
        "session_id": sid,
        "coverage": {"session-store": "captured", "transcript": "captured"},
        "record_count": 1,
        "shards": [
            {
                "name": shard_name,
                "record_count": 1,
                "sha256": shard_sha,
                "bytes": len(shard_bytes),
            }
        ],
    }
    (session / ARTIFACT).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(UsageEvidenceError, match="key is invalid"):
        load_session_evidence_from_reader(
            sid,
            lambda name, _limit: (session / name).read_bytes()
            if (session / name).is_file()
            else None,
        )


def test_ordinary_v1_capture_does_not_scan_session_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary v1-only initial and unchanged captures must not enumerate the session dir."""
    import os as _os

    sid = "v1-no-scan"
    session = _create_session(tmp_path, sid, include_transcript_usage=False)
    _create_distinct_store(tmp_path, sid, 5)
    real_session = session.resolve()
    real_scandir = _os.scandir
    session_scans = 0

    def _counting_scandir(path: Any = ".") -> Any:
        nonlocal session_scans
        if isinstance(path, int):
            session_scans += 1
        elif isinstance(path, (str, _os.PathLike)) and Path(path).resolve() == real_session:
            session_scans += 1
        return real_scandir(path)

    monkeypatch.setattr(_os, "scandir", _counting_scandir)
    first = capture_usage(tmp_path, None, allow_sharded=False)
    assert first.complete and first.updated == 1
    assert session_scans == 0

    second = capture_usage(tmp_path, None, allow_sharded=False)
    assert second.complete and second.updated == 0
    assert session_scans == 0

    # Format transition v2 -> v1 still enumerates and cleans up obsolete shards.
    sid2 = "v2-to-v1"
    session2 = _create_session(tmp_path, sid2, include_transcript_usage=False)
    real_session = session2.resolve()
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    coverage = {"session-store": "captured", "transcript": "captured"}
    recs = [
        {
            "source": "session-store",
            "session_id": sid2,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"k-{i}",
                "input_tokens": 5,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        session2, sid2, [recs], coverage=coverage, allow_sharded=True,
    )
    shard_files = [p for p in session2.iterdir() if usage_evidence_shard_number(p.name) is not None]
    assert len(shard_files) >= 2

    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 20_000)
    session_scans = 0
    assert merge_session_evidence_pages(
        session2, sid2, [recs], coverage=coverage, allow_sharded=False,
    )
    assert session_scans == 1
    assert json.loads((session2 / ARTIFACT).read_text(encoding="utf-8"))["version"] == 1
    assert [p for p in session2.iterdir() if usage_evidence_shard_number(p.name) is not None] == []


@pytest.mark.parametrize("target_name", ["ssh", "ssh-tunnel", "ingest"])
def test_unsupported_remote_targets_reject_sharded_capture_and_transfer_before_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_name: str,
) -> None:
    """rsync-based remote targets refuse sharded v2 capture and transfer before effects."""
    import subprocess as _subprocess
    from agent_logger import usage_capture
    from agent_logger.sync.targets import build_target

    data = _cfg(tmp_path, usage_capture_sharded=True).as_dict()
    data["sync"]["target"] = target_name
    if target_name in ("ssh", "ssh-tunnel"):
        data["sync"]["targets"][target_name] = {"host": "example-host", "remote_path": "/srv/logs"}
    else:
        data["sync"]["targets"]["ingest"] = {"url": "rsync://example-host/logs"}
    cfg = Config(data, tmp_path / "home")

    sid = "remote-sharded"
    session = _create_session(cfg.sync_source, sid, include_transcript_usage=False)
    _create_distinct_store(cfg.sync_source, sid, 5)

    called_capture = False
    called_subprocess = False

    def _forbid_capture(*args: Any, **kwargs: Any) -> Any:
        nonlocal called_capture
        called_capture = True
        raise AssertionError("capture must not run when target refuses sharded v2")

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        nonlocal called_subprocess
        called_subprocess = True
        raise AssertionError("rsync must not run when target refuses sharded v2")

    monkeypatch.setattr(usage_capture, "capture_for_sync_outcome", _forbid_capture)
    monkeypatch.setattr(_subprocess, "run", _forbid_subprocess)

    # 1. Scheduled sync with sync.usage_capture_sharded=True refuses before capture or rsync.
    assert engine.run_sync(cfg) == 1
    assert not called_capture
    assert not called_subprocess
    assert not (session / ARTIFACT).exists()

    # 2. Direct target.push() on an existing v2 sharded bundle (even after updating shards)
    #    refuses before spawning rsync --delete so remote last-good shards stay untouched.
    monkeypatch.setattr(usage_ledger, "MAX_RECORDS", 2)
    monkeypatch.setattr(usage_ledger, "MAX_SESSION_RECORDS", 2 * usage_ledger.MAX_SHARDS)
    coverage = {"session-store": "captured", "transcript": "captured"}
    recs = [
        {
            "source": "session-store",
            "session_id": sid,
            "values": {
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "model": "model-a",
                "api_call_id": f"r-{i}",
                "input_tokens": 10,
            },
        }
        for i in range(4)
    ]
    assert merge_session_evidence_pages(
        session, sid, [recs], coverage=coverage, allow_sharded=True,
    )
    target = build_target(target_name, cfg.target_options(target_name))
    push_res = target.push(cfg.sync_source, "synthetic", {sid})
    assert not push_res.ok
    assert "sharded v2 usage-evidence" in push_res.detail
    assert not called_subprocess








