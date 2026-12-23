"""Synthetic tests for distinct transfer and usage-accounting sync outcomes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from agent_logger.config import Config, load_config
from agent_logger.sync import engine, meta
from agent_logger.sync.health import classify_sync_health
from agent_logger.sync.targets.base import PushResult, SyncStatus
from agent_logger.usage_ledger import ARTIFACT
from agent_logger.usage_sqlite import UsageTimeLimitError


def _write_session(source: Path, sid: str, *, with_transcript: bool = True) -> Path:
    session = source / "session-state" / sid
    session.mkdir(parents=True, exist_ok=True)
    if with_transcript:
        event = {
            "id": f"ev-{sid}",
            "type": "session.usage_record",
            "timestamp": "2026-01-01T00:00:00Z",
            "data": {
                "usage": {
                    "model": "model-a",
                    "inputTokens": 10,
                    "outputTokens": 2,
                    "apiCallId": f"call-{sid}",
                    "accounting": {
                        "sourceSessionId": sid,
                        "sequence": 1,
                        "usageId": f"u-{sid}",
                    },
                }
            },
        }
        (session / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    return session


def _write_store(source: Path, counts: dict[str, int]) -> None:
    db_path = source / "session-store.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS assistant_usage_events "
            "(session_id TEXT, created_at TEXT, model TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER)"
        )
        db.execute("DELETE FROM assistant_usage_events")
        for sid, count in counts.items():
            db.executemany(
                "INSERT INTO assistant_usage_events VALUES(?,?,?,?,?)",
                [(sid, "2026-01-01T00:00:00Z", "model-a", 10, 2)] * count,
            )


def _cfg(tmp_path: Path) -> Config:
    data = load_config(home=tmp_path / "home", include_repo=False).as_dict()
    data["sync"]["source"] = str(tmp_path / "source")
    data["sync"]["targets"]["local"]["path"] = str(tmp_path / "dest")
    data["sync"]["compact"] = {"enabled": False}
    data["sync"]["process_logs"] = {"enabled": False}
    data["machine"] = {"name": "synthetic"}
    return Config(data, tmp_path / "home")


def test_clean_pass_reports_transfer_and_accounting_ok(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _cfg(tmp_path)
    _write_session(cfg.sync_source, "s-a")
    _write_session(cfg.sync_source, "s-b")
    _write_store(cfg.sync_source, {"s-a": 2, "s-b": 3})

    assert engine.run_sync(cfg) == 0
    captured = capsys.readouterr()
    assert "session-sync: transfer ok " in captured.out
    assert "session-sync: summary pass=ok transfer=ok accounting=ok (updated=2)" in captured.out
    assert "accounting incomplete" not in captured.err
    assert "push failed" not in captured.err
    assert "session-sync: summary" not in captured.err

    recorded = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert recorded is not None
    assert recorded["status"] == "ok"
    assert recorded["pass_outcome"]["status"] == "ok"
    assert recorded["pass_outcome"]["exit_code"] == 0
    assert recorded["pass_outcome"]["transfer_status"] == "ok"
    assert recorded["pass_outcome"]["accounting_status"] == "ok"
    assert recorded["accounting"]["status"] == "ok"
    assert recorded["accounting"]["complete"] is True
    assert recorded["accounting"]["updated_sessions"] == 2
    assert recorded["accounting"]["deferred_count"] == 0
    assert recorded["accounting"]["missing_transcript_count"] == 0
    assert recorded["accounting"]["budget_exceeded_count"] == 0

    assert engine.do_status(cfg) == 0
    status_out = capsys.readouterr().out
    assert "latest_status:  ok" in status_out
    assert "transfer_status: ok" in status_out
    assert "accounting:     ok" in status_out
    assert "  updated: 2" in status_out

    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=True,
    ) == 0
    health_payload = json.loads(capsys.readouterr().out)
    assert health_payload["health"] == "healthy"
    machine = health_payload["machines"][0]
    assert machine["reason"] == "fresh_complete"
    assert machine["latest_status"] == "ok"
    assert machine["transfer_status"] == "ok"
    assert machine["accounting_status"] == "ok"


def test_mixed_outcome_exposes_transfer_ok_and_accounting_breakdown_preserving_last_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger import usage_sqlite
    from agent_logger.usage_transcript import MAX_TRANSCRIPT_BYTES

    cfg = _cfg(tmp_path)
    # Seed last-good accounting evidence for s-overbudget before it exceeds the row budget.
    s_ok = _write_session(cfg.sync_source, "s-ok")
    s_over = _write_session(cfg.sync_source, "s-overbudget")
    _write_store(cfg.sync_source, {"s-ok": 2, "s-overbudget": 2})
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()
    last_good_over = (s_over / ARTIFACT).read_bytes()

    # Bound single-session paging to 1 page so 20,001 rows still exhausts the finite row budget.
    monkeypatch.setattr(usage_sqlite, "MAX_SESSION_PAGES", 1)

    # Now introduce a realistic mixed pass:
    # - 2 sessions with missing transcripts
    # - 1 session whose store rows exceed the 20,000-row reader budget (no budget loosening)
    # - 1 session with a normal resumable transcript deferral (> MAX_TRANSCRIPT_BYTES)
    # - 1 healthy sibling that receives new data
    _write_session(cfg.sync_source, "s-missing-1", with_transcript=False)
    _write_session(cfg.sync_source, "s-missing-2", with_transcript=False)
    s_deferred = _write_session(cfg.sync_source, "s-deferred")
    usage_line = (s_deferred / "events.jsonl").read_bytes()
    padding = json.dumps({"type": "assistant.message", "data": {"content": "x" * 1024}}).encode() + b"\n"
    with (s_deferred / "events.jsonl").open("wb") as stream:
        for _ in range(MAX_TRANSCRIPT_BYTES // len(padding) + 1):
            stream.write(padding)
        stream.write(usage_line)
    with (s_ok / "events.jsonl").open("ab") as stream:
        stream.write(b'{"type":"test.marker"}\n')
    _write_store(
        cfg.sync_source,
        {
            "s-ok": 2,
            "s-overbudget": 20001,
            "s-missing-1": 1,
            "s-missing-2": 1,
            "s-deferred": 1,
        },
    )

    assert engine.run_sync(cfg) == 1
    captured = capsys.readouterr()

    # Transfer succeeded and published the new session bytes.
    assert "session-sync: transfer ok " in captured.out
    assert "session-sync: ok " not in captured.out
    published_ok = tmp_path / "dest" / "synthetic" / "session-state" / "s-ok" / "events.jsonl"
    assert b"test.marker" in published_ok.read_bytes()

    # Last good evidence on the over-budget session was preserved untouched.
    assert (s_over / ARTIFACT).read_bytes() == last_good_over

    # Final summary distinctly reports transfer=ok and accounting=failed with category counts.
    assert "session-sync: summary pass=failed transfer=ok accounting=failed (" in captured.err
    assert "deferred=1" in captured.err
    assert "missing_transcript=2" in captured.err
    assert "row_budget_exceeded=1" in captured.err

    # Persisted metadata exposes transfer leg health AND distinct pass/accounting outcomes.
    recorded = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert recorded is not None
    assert recorded["status"] == "ok"  # transfer leg aggregate
    assert recorded["pass_outcome"]["status"] == "failed"
    assert recorded["pass_outcome"]["exit_code"] == 1
    assert recorded["pass_outcome"]["transfer_status"] == "ok"
    assert recorded["pass_outcome"]["accounting_status"] == "failed"
    acc = recorded["accounting"]
    assert acc["status"] == "failed"
    assert acc["complete"] is False
    assert acc["deferred_count"] == 1
    assert acc["missing_transcript_count"] == 2
    assert acc["row_budget_exceeded_count"] == 1
    assert acc["time_budget_exceeded_count"] == 0
    assert acc["budget_exceeded_count"] == 1
    assert acc["failure_count"] == 1
    assert acc["other_failure_count"] == 0

    # `session-sync status` must NOT show `latest_status: ok` for a failed pass.
    assert engine.do_status(cfg) == 0
    status_out = capsys.readouterr().out
    assert "latest_status:  failed" in status_out
    assert "transfer_status: ok" in status_out
    assert "accounting:     failed" in status_out
    assert "  deferred: 1" in status_out
    assert "  missing_transcript: 2" in status_out
    assert "  row_budget_exceeded: 1" in status_out

    # `session-sync health` reports unhealthy (accounting_failed), never fresh_complete.
    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 1
    health_text = capsys.readouterr().out
    assert "synthetic: unhealthy (accounting_failed)" in health_text
    assert "status=failed, transfer=ok, accounting=failed" in health_text

    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=True,
    ) == 1
    health_json = json.loads(capsys.readouterr().out)
    machine = health_json["machines"][0]
    assert machine["health"] == "unhealthy"
    assert machine["reason"] == "accounting_failed"
    assert machine["transfer_status"] == "ok"
    assert machine["accounting_status"] == "failed"
    assert machine["accounting"]["missing_transcript_count"] == 2
    assert machine["accounting"]["row_budget_exceeded_count"] == 1
    assert machine["accounting"]["deferred_count"] == 1

    # Recovery: once the over-budget session and missing transcripts are resolved
    # and the deferred transcript converges, a heartbeat/no-change pass clears the failure.
    _write_session(cfg.sync_source, "s-missing-1", with_transcript=True)
    _write_session(cfg.sync_source, "s-missing-2", with_transcript=True)
    _write_store(
        cfg.sync_source,
        {"s-ok": 2, "s-overbudget": 2, "s-missing-1": 1, "s-missing-2": 1, "s-deferred": 1},
    )
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()
    # Second clean pass exercises the heartbeat (no-change) path cleanly.
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()
    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: healthy (fresh_complete)" in capsys.readouterr().out


def test_normal_deferrals_and_missing_transcripts_are_distinguished_without_failing_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger.usage_transcript import MAX_TRANSCRIPT_BYTES

    cfg = _cfg(tmp_path)
    # 1. Normal resumable transcript deferral only -> pass=deferred, exit=0, health=degraded.
    s_def = _write_session(cfg.sync_source, "s-def")
    usage_line = (s_def / "events.jsonl").read_bytes()
    padding = json.dumps({"type": "assistant.message", "data": {"content": "y" * 1024}}).encode() + b"\n"
    with (s_def / "events.jsonl").open("wb") as stream:
        for _ in range(MAX_TRANSCRIPT_BYTES // len(padding) + 1):
            stream.write(padding)
        stream.write(usage_line)
    _write_store(cfg.sync_source, {"s-def": 1})

    assert engine.run_sync(cfg) == 0
    out = capsys.readouterr().out
    assert "session-sync: summary pass=deferred transfer=ok accounting=deferred (" in out
    assert "deferred=1" in out
    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: degraded (accounting_deferred)" in capsys.readouterr().out

    # Converge s-def, then remove a sibling's transcript -> pass=incomplete, exit=0, health=degraded.
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()
    prior_def = (s_def / ARTIFACT).read_bytes()
    (s_def / "events.jsonl").unlink()

    assert engine.run_sync(cfg) == 0
    out2 = capsys.readouterr().out
    assert "session-sync: summary pass=incomplete transfer=ok accounting=incomplete (" in out2
    assert "missing_transcript=1" in out2
    # Prior transcript records remain preserved inside usage-evidence.json.
    evidence = json.loads((s_def / ARTIFACT).read_text(encoding="utf-8"))
    prior_evidence = json.loads(prior_def.decode("utf-8"))
    assert len(evidence["records"]) == len(prior_evidence["records"])
    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: degraded (accounting_incomplete)" in capsys.readouterr().out


def test_true_transfer_failure_is_distinct_from_accounting_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _cfg(tmp_path)
    _write_session(cfg.sync_source, "s1")
    _write_store(cfg.sync_source, {"s1": 2})

    # First-ever pass fails transfer: exits 1, reports transfer=failed, does not fabricate sync-meta.
    monkeypatch.setattr(
        engine,
        "_push_incremental",
        lambda *_a, **_kw: PushResult(ok=False, detail="simulated transport failure"),
    )
    assert engine.run_sync(cfg) == 1
    err = capsys.readouterr().err
    assert "session-sync: push failed: simulated transport failure" in err
    assert "session-sync: summary pass=failed transfer=failed accounting=ok (updated=1)" in err
    assert not (tmp_path / "dest" / "synthetic" / "sync-meta.json").exists()

    # Now run a clean pass, then a subsequent transfer failure -> status & health show transfer_failed.
    monkeypatch.undo()
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()
    prior_meta = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert prior_meta is not None

    monkeypatch.setattr(
        engine,
        "_push_incremental",
        lambda *_a, **_kw: PushResult(ok=False, detail="disk unreachable"),
    )
    assert engine.run_sync(cfg) == 1
    err2 = capsys.readouterr().err
    assert "session-sync: summary pass=failed transfer=failed accounting=ok (updated=0)" in err2

    updated = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert updated is not None
    assert updated["last_sync_utc"] == prior_meta["last_sync_utc"]
    assert updated["session_count"] == prior_meta["session_count"]
    assert updated["pass_outcome"]["status"] == "failed"
    assert updated["pass_outcome"]["transfer_status"] == "failed"
    assert updated["pass_outcome"]["transfer_detail"] == "disk unreachable"
    assert updated["pass_outcome"]["accounting_status"] == "ok"

    assert engine.do_status(cfg) == 0
    status_out = capsys.readouterr().out
    assert "latest_status:  failed" in status_out
    assert "transfer_status: failed (disk unreachable)" in status_out
    assert "accounting:     ok" in status_out

    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 1
    health_out = capsys.readouterr().out
    assert "synthetic: unhealthy (transfer_failed)" in health_out
    assert "status=failed, transfer=failed, accounting=ok" in health_out


def test_time_budget_exceeded_is_counted_distinctly_and_preserves_last_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger import usage_capture

    cfg = _cfg(tmp_path)
    s1 = _write_session(cfg.sync_source, "s1")
    _write_store(cfg.sync_source, {"s1": 2})
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()
    prior = (s1 / ARTIFACT).read_bytes()

    def _timeout(_path: Path, _session_ids: set[str]) -> dict[str, Any]:
        raise UsageTimeLimitError("accounting store read exceeded time budget")

    monkeypatch.setattr(usage_capture, "read_sqlite_usage", _timeout)
    assert engine.run_sync(cfg) == 1
    err = capsys.readouterr().err
    assert "time_budget_exceeded=1" in err
    assert (s1 / ARTIFACT).read_bytes() == prior
    recorded = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert recorded is not None
    assert recorded["accounting"]["time_budget_exceeded_count"] == 1
    assert recorded["accounting"]["row_budget_exceeded_count"] == 0
    assert recorded["accounting"]["budget_exceeded_count"] == 1


def test_pass_outcome_validation_fails_closed_and_heartbeat_preserves_partial_transfer(
    tmp_path: Path,
) -> None:
    meta.write_sync_meta(
        tmp_path, "machine", "local", "partial", 3, deferred_files=["session-state/s1/locked"],
    )
    resolved = meta.write_pass_outcome_meta(
        tmp_path,
        {
            "status": "ok",
            "exit_code": 0,
            "recorded_utc": "2026-01-01T00:00:00Z",
            "transfer_status": "unchanged",
            "accounting_status": "ok",
            "process_logs_failed": False,
            "worktree_state_failed": False,
        },
        {
            "status": "ok",
            "complete": True,
            "updated_sessions": 0,
            "deferred_count": 0,
            "missing_transcript_count": 0,
            "missing_store": False,
            "missing_source": False,
            "row_budget_exceeded_count": 0,
            "time_budget_exceeded_count": 0,
            "budget_exceeded_count": 0,
            "failure_count": 0,
            "other_failure_count": 0,
            "gap_count": 0,
            "rebuilt_count": 0,
        },
    )
    assert resolved["transfer_status"] == "partial"
    assert resolved["status"] == "partial"

    # Contradictory metadata (pass_outcome says transfer ok while session-state leg is partial)
    # must fail closed as unhealthy (invalid_pass_outcome).
    tampered = meta.read_sync_meta(tmp_path)
    assert tampered is not None
    tampered["pass_outcome"]["transfer_status"] = "ok"
    tampered["pass_outcome"]["status"] = "ok"
    classified = classify_sync_health(
        "machine",
        SyncStatus(supported=True, metadata=tampered),
        max_age_hours=12,
        partial_threshold=3,
    )
    assert classified.health == "unhealthy"
    assert classified.reason == "invalid_pass_outcome"

    # Missing accounting counterpart also fails closed.
    tampered2 = meta.read_sync_meta(tmp_path)
    assert tampered2 is not None
    del tampered2["accounting"]
    classified2 = classify_sync_health(
        "machine",
        SyncStatus(supported=True, metadata=tampered2),
        max_age_hours=12,
        partial_threshold=3,
    )
    assert classified2.health == "unhealthy"
    assert classified2.reason == "invalid_pass_outcome"


def test_process_log_only_partial_leg_prevents_false_ok_pass_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    data = _cfg(tmp_path).as_dict()
    data["sync"]["process_logs"] = {
        "enabled": True,
        "source": str(tmp_path / "missing-logs"),
    }
    cfg = Config(data, tmp_path / "home")
    _write_session(cfg.sync_source, "s1")
    _write_store(cfg.sync_source, {"s1": 1})

    # Session transfer and accounting both succeed, while the process-log leg
    # records a partial transfer (missing log source, no hard failure).
    assert engine.run_sync(cfg) == 0
    out = capsys.readouterr().out
    assert "session-sync: summary pass=partial transfer=partial accounting=ok (updated=1)" in out

    recorded = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert recorded is not None
    assert recorded["status"] == "partial"
    assert recorded["sync_legs"]["session-state"]["status"] == "ok"
    assert recorded["sync_legs"]["process-logs"]["status"] == "partial"
    assert recorded["pass_outcome"]["status"] == "partial"
    assert recorded["pass_outcome"]["transfer_status"] == "partial"

    assert engine.do_status(cfg) == 0
    status_out = capsys.readouterr().out
    assert "latest_status:  partial" in status_out
    assert "transfer_status: partial" in status_out

    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: degraded (transient_partial)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("status", ["ok"]),
        ("transfer_status", {"status": "ok"}),
        ("accounting_status", ["ok"]),
    ],
)
def test_fleet_health_handles_unhashable_pass_outcome_status_fields(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
    bad_value: object,
) -> None:
    cfg = _cfg(tmp_path)
    dest = tmp_path / "dest"
    meta.write_sync_meta(dest / "healthy-box", "healthy-box", "local", "ok", 2)
    meta.write_sync_meta(dest / "corrupt-box", "corrupt-box", "local", "ok", 1)
    corrupt = meta.read_sync_meta(dest / "corrupt-box")
    assert corrupt is not None
    corrupt["pass_outcome"] = {
        "status": "ok",
        "exit_code": 0,
        "recorded_utc": "2026-01-01T00:00:00Z",
        "transfer_status": "ok",
        "accounting_status": "ok",
        "process_logs_failed": False,
        "worktree_state_failed": False,
    }
    corrupt["pass_outcome"][field] = bad_value
    corrupt["accounting"] = {
        "status": "ok",
        "complete": True,
        "updated_sessions": 0,
        "deferred_count": 0,
        "missing_transcript_count": 0,
        "missing_store": False,
        "missing_source": False,
        "row_budget_exceeded_count": 0,
        "time_budget_exceeded_count": 0,
        "budget_exceeded_count": 0,
        "failure_count": 0,
        "other_failure_count": 0,
        "gap_count": 0,
        "rebuilt_count": 0,
    }
    (dest / "corrupt-box" / "sync-meta.json").write_text(
        json.dumps(corrupt), encoding="utf-8",
    )

    assert engine.do_health(
        cfg, fleet=True, machines=[], max_age_hours=12, partial_threshold=3, json_output=True,
    ) == 1
    payload = json.loads(capsys.readouterr().out)
    by_machine = {entry["machine"]: entry for entry in payload["machines"]}
    assert by_machine["healthy-box"]["health"] == "healthy"
    assert by_machine["corrupt-box"]["health"] == "unhealthy"
    assert by_machine["corrupt-box"]["reason"] == "invalid_pass_outcome"


def test_full_reconciliation_preserves_earlier_batch_deferral_when_final_batch_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger.sync.targets import filesystem

    data = _cfg(tmp_path).as_dict()
    data["sync"]["change_tracking"] = {"enabled": True, "batch_size": 1}
    cfg = Config(data, tmp_path / "home")
    _write_session(cfg.sync_source, "s1")
    _write_session(cfg.sync_source, "s2")
    _write_store(cfg.sync_source, {"s1": 1, "s2": 1})

    real_copy = filesystem._copy_replace
    deferred_once = False

    def _lock_first_batch(src: Path, dst: Path) -> None:
        nonlocal deferred_once
        if not deferred_once and src.name == "events.jsonl" and src.parent.name == "s1":
            deferred_once = True
            raise filesystem._LockedSourceFile("simulated locked file in batch 1")
        real_copy(src, dst)

    monkeypatch.setattr(filesystem, "_copy_replace", _lock_first_batch)
    assert engine.run_sync(cfg, full=True) == 0
    assert deferred_once
    out = capsys.readouterr().out
    assert "session-sync: summary pass=partial transfer=partial accounting=ok" in out

    recorded = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert recorded is not None
    assert recorded["status"] == "partial"
    assert recorded["sync_legs"]["session-state"]["status"] == "partial"
    assert recorded["sync_legs"]["session-state"]["deferred_file_count"] == 1
    assert any("s1" in p for p in recorded["sync_legs"]["session-state"]["deferred_files"])
    assert recorded["pass_outcome"]["status"] == "partial"
    assert recorded["pass_outcome"]["transfer_status"] == "partial"

    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: degraded (transient_partial)" in capsys.readouterr().out


def test_post_notify_observes_persisted_pass_outcome_before_callback_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger import usage_sqlite

    monkeypatch.setattr(usage_sqlite, "MAX_SESSION_PAGES", 1)
    data = _cfg(tmp_path).as_dict()
    data["sync"]["notify"] = {"url": "https://example.test/hook", "timeout": 1}
    cfg = Config(data, tmp_path / "home")
    _write_session(cfg.sync_source, "s-over")
    _write_store(cfg.sync_source, {"s-over": 20001})

    observed: dict[str, Any] = {}

    def _inspect_on_notify(
        url: str, machine: str, **_kwargs: Any,
    ) -> bool:
        recorded = meta.read_sync_meta(tmp_path / "dest" / machine)
        observed["meta"] = recorded
        observed["health"] = classify_sync_health(
            machine,
            SyncStatus(supported=True, metadata=recorded),
            max_age_hours=12,
            partial_threshold=3,
        )
        return True

    monkeypatch.setattr(engine, "post_notify", _inspect_on_notify)
    assert engine.run_sync(cfg) == 1
    _ = capsys.readouterr()
    assert observed["meta"] is not None
    assert observed["meta"]["pass_outcome"]["status"] == "failed"
    assert observed["meta"]["pass_outcome"]["transfer_status"] == "ok"
    assert observed["meta"]["accounting"]["status"] == "failed"
    assert observed["health"].health == "unhealthy"
    assert observed["health"].reason == "accounting_failed"


def test_validation_rejects_partial_transfer_status_with_clean_leg_metadata(
    tmp_path: Path,
) -> None:
    meta.write_sync_meta(tmp_path, "machine", "local", "ok", 2)
    tampered = meta.read_sync_meta(tmp_path)
    assert tampered is not None
    tampered["pass_outcome"] = {
        "status": "partial",
        "exit_code": 0,
        "recorded_utc": "2026-01-01T00:00:00Z",
        "transfer_status": "partial",
        "accounting_status": "ok",
        "process_logs_failed": False,
        "worktree_state_failed": False,
    }
    tampered["accounting"] = {
        "status": "ok",
        "complete": True,
        "updated_sessions": 2,
        "deferred_count": 0,
        "missing_transcript_count": 0,
        "missing_store": False,
        "missing_source": False,
        "row_budget_exceeded_count": 0,
        "time_budget_exceeded_count": 0,
        "budget_exceeded_count": 0,
        "failure_count": 0,
        "other_failure_count": 0,
        "gap_count": 0,
        "rebuilt_count": 0,
    }
    classified = classify_sync_health(
        "machine",
        SyncStatus(supported=True, metadata=tampered),
        max_age_hours=12,
        partial_threshold=3,
    )
    assert classified.health == "unhealthy"
    assert classified.reason == "invalid_pass_outcome"


@pytest.mark.parametrize("flag", ["missing_store", "missing_source"])
def test_validation_rejects_missing_store_or_missing_source_with_zero_gaps(
    tmp_path: Path, flag: str,
) -> None:
    meta.write_sync_meta(tmp_path, "machine", "local", "ok", 2)
    tampered = meta.read_sync_meta(tmp_path)
    assert tampered is not None
    tampered["pass_outcome"] = {
        "status": "ok",
        "exit_code": 0,
        "recorded_utc": "2026-01-01T00:00:00Z",
        "transfer_status": "ok",
        "accounting_status": "ok",
        "process_logs_failed": False,
        "worktree_state_failed": False,
    }
    tampered["accounting"] = {
        "status": "ok",
        "complete": True,
        "updated_sessions": 0,
        "deferred_count": 0,
        "missing_transcript_count": 0,
        "missing_store": flag == "missing_store",
        "missing_source": flag == "missing_source",
        "row_budget_exceeded_count": 0,
        "time_budget_exceeded_count": 0,
        "budget_exceeded_count": 0,
        "failure_count": 0,
        "other_failure_count": 0,
        "gap_count": 0,
        "rebuilt_count": 0,
    }
    classified = classify_sync_health(
        "machine",
        SyncStatus(supported=True, metadata=tampered),
        max_age_hours=12,
        partial_threshold=3,
    )
    assert classified.health == "unhealthy"
    assert classified.reason == "invalid_pass_outcome"


def test_full_reconciliation_clears_earlier_index_deferral_when_later_batch_copies_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger.sync.targets import filesystem

    data = _cfg(tmp_path).as_dict()
    data["sync"]["change_tracking"] = {"enabled": True, "batch_size": 1}
    cfg = Config(data, tmp_path / "home")
    _write_session(cfg.sync_source, "s1")
    _write_session(cfg.sync_source, "s2")
    _write_store(cfg.sync_source, {"s1": 1, "s2": 1})

    real_copy = filesystem._copy_replace
    deferred_index_once = False

    def _lock_index_in_batch_one(src: Path, dst: Path) -> None:
        nonlocal deferred_index_once
        if not deferred_index_once and src.name == "session-store.db":
            deferred_index_once = True
            raise filesystem._LockedSourceFile("simulated locked session-store.db in batch 1")
        real_copy(src, dst)

    monkeypatch.setattr(filesystem, "_copy_replace", _lock_index_in_batch_one)
    assert engine.run_sync(cfg, full=True) == 0
    assert deferred_index_once
    out = capsys.readouterr().out
    assert "session-sync: summary pass=ok transfer=ok accounting=ok" in out

    recorded = meta.read_sync_meta(tmp_path / "dest" / "synthetic")
    assert recorded is not None
    assert recorded["status"] == "ok"
    assert recorded["sync_legs"]["session-state"]["status"] == "ok"
    assert recorded["pass_outcome"]["status"] == "ok"
    assert recorded["pass_outcome"]["transfer_status"] == "ok"

    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: healthy (fresh_complete)" in capsys.readouterr().out


def test_log_only_retry_recovers_persisted_pass_outcome_without_session_transfer(
    tmp_path: Path,
) -> None:
    from agent_logger.sync.targets.filesystem import LocalTarget

    target = LocalTarget({"path": str(tmp_path / "dest")})
    root = tmp_path / "dest" / "machine"
    meta.write_sync_meta(root, "machine", "local", "ok", 7)
    meta.write_pass_outcome_meta(
        root,
        {
            "status": "ok",
            "exit_code": 0,
            "recorded_utc": "2026-01-01T00:00:00Z",
            "transfer_status": "ok",
            "accounting_status": "ok",
            "process_logs_failed": False,
            "worktree_state_failed": False,
        },
        {
            "status": "ok",
            "complete": True,
            "updated_sessions": 0,
            "deferred_count": 0,
            "missing_transcript_count": 0,
            "missing_store": False,
            "missing_source": False,
            "row_budget_exceeded_count": 0,
            "time_budget_exceeded_count": 0,
            "budget_exceeded_count": 0,
            "failure_count": 0,
            "other_failure_count": 0,
            "gap_count": 0,
            "rebuilt_count": 0,
        },
    )

    missing_logs = tmp_path / "missing-logs"
    assert target.push_process_logs(missing_logs, "machine").ok
    partial_meta = meta.read_sync_meta(root)
    assert partial_meta is not None
    assert partial_meta["status"] == "partial"
    assert partial_meta["pass_outcome"]["transfer_status"] == "partial"
    assert partial_meta["pass_outcome"]["status"] == "partial"

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "process-123-456.log").write_text("evidence\n", encoding="utf-8")
    assert target.push_process_logs(logs, "machine").ok
    recovered = meta.read_sync_meta(root)
    assert recovered is not None
    assert recovered["status"] == "ok"
    assert recovered["pass_outcome"]["transfer_status"] == "ok"
    assert recovered["pass_outcome"]["status"] == "ok"

    classified = classify_sync_health(
        "machine",
        SyncStatus(supported=True, metadata=recovered),
        max_age_hours=12,
        partial_threshold=3,
    )
    assert classified.health == "healthy"
    assert classified.reason == "fresh_complete"


def test_corrupt_pass_outcome_preserves_process_log_deferral_on_heartbeat_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    data = _cfg(tmp_path).as_dict()
    data["sync"]["process_logs"] = {
        "enabled": True,
        "source": str(tmp_path / "missing-logs"),
    }
    cfg = Config(data, tmp_path / "home")
    _write_session(cfg.sync_source, "s1")
    _write_store(cfg.sync_source, {"s1": 1})

    # Seed a clean initial pass (with an existing log source) so the next pass
    # takes the no-change heartbeat path.
    logs = tmp_path / "missing-logs"
    logs.mkdir()
    (logs / "process-1-2.log").write_text("ok\n", encoding="utf-8")
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()

    # Corrupt pass_outcome in sync-meta.json and remove the log source before
    # the next no-change pass.
    root = tmp_path / "dest" / "synthetic"
    corrupted = meta.read_sync_meta(root)
    assert corrupted is not None
    corrupted["pass_outcome"] = {"status": ["corrupt"]}
    (root / "sync-meta.json").write_text(json.dumps(corrupted), encoding="utf-8")
    (logs / "process-1-2.log").unlink()
    logs.rmdir()

    # Heartbeat + missing log source + closeout must preserve the observed
    # partial process-log leg rather than reporting healthy (fresh_complete).
    assert engine.run_sync(cfg) == 0
    out = capsys.readouterr().out
    assert "session-sync: summary pass=partial transfer=partial accounting=ok" in out
    recorded = meta.read_sync_meta(root)
    assert recorded is not None
    assert recorded["status"] == "partial"
    assert recorded["sync_legs"]["process-logs"]["status"] == "partial"
    assert recorded["pass_outcome"]["status"] == "partial"
    assert recorded["pass_outcome"]["transfer_status"] == "partial"
    assert engine.do_health(
        cfg, fleet=False, machines=[], max_age_hours=12, partial_threshold=3, json_output=False,
    ) == 0
    assert "synthetic: degraded (transient_partial)" in capsys.readouterr().out





