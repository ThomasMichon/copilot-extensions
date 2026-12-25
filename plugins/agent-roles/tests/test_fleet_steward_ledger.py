"""Unit tests for the upstream SQLite fleet steward ledger CLI and store."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "monitor-agent-fleet"
    / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fleet_steward_ledger as cli  # noqa: E402
import fleet_steward_reports as reports  # noqa: E402
import fleet_steward_schema as schema  # noqa: E402
import fleet_steward_store as store  # noqa: E402


def test_ledger_crud_append_notes_and_packet(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite3"
    conn = schema.open_ledger(db)
    try:
        wt = store.upsert_worktree(
            conn,
            "host-a-20260101-abcd",
            host="host-a",
            project="demo-repo",
            charter_kind="completion",
            root_goal="Ship upstream SQLite ledger",
            root_source="operator-defined verbatim",
            disposition="running",
            brief="Implementing tests",
            active_prs=[{"repo": "org/demo", "number": 42, "state": "open"}],
        )
        assert wt["short_id"] == "abcd"
        assert wt["project"] == "demo-repo"

        # Partial update preserves untouched fields.
        updated = store.upsert_worktree(conn, "host-a-20260101-abcd", disposition="required_wait", wait_class="review")
        assert updated["root_goal"] == "Ship upstream SQLite ledger"
        assert updated["disposition"] == "required_wait"

        # Thread upsert with --append-notes preserves earlier notes.
        store.upsert_thread(
            conn,
            "T-self-improvement",
            kind="self-improvement",
            origin="sweep-1",
            owner="steward",
            notes="learning-1",
        )
        t2 = store.upsert_thread(
            conn, "T-self-improvement", notes="learning-2", append_notes=True
        )
        assert t2["notes"] == "learning-1\nlearning-2"

        # Steer dedup rejects duplicate open steer for same worktree + issue_key.
        s1 = store.record_steer(conn, worktree_id="abcd", issue_key="idle-head", msg_id="m1")
        assert s1["worktree_id"] == "host-a-20260101-abcd"
        with pytest.raises(schema.LedgerError):
            store.record_steer(conn, worktree_id="abcd", issue_key="idle-head", msg_id="m2")

        # Decision packet resolves by 4-char short ID and renders standalone Markdown.
        store.add_grant_hold(
            conn,
            grant_id="hold-1",
            target_or_class="abcd",
            kind="hold",
            verbatim_text="Hold deploy until review",
            origin_ref="op-msg-1",
        )
        pkt = store.build_decision_packet(conn, "abcd")
        assert pkt["worktree_id"] == "host-a-20260101-abcd"
        assert len(pkt["decision_context"]["active_grants_holds"]) == 1
        md = store.format_decision_packet_md(pkt)
        assert "Ship upstream SQLite ledger" in md
        assert "org/demo#42" in md
    finally:
        conn.close()


def test_claims_plan_accepts_producer_outbound_inbound_and_requires_full_ref() -> None:
    payload = {
        "worktree_id": "parent-1234",
        "outbound": [
            {"kind": "pr", "ref": "org/repo#10", "state": "active", "pr_state": "merged"},
            {"kind": "pr", "ref": "org/repo#11", "state": "active", "pr_state": "open"},
            {"kind": "worktree", "ref": "host/repo/child-9999", "state": "at-rest"},
            {"kind": "worktree", "ref": "other-host/repo/other-9999", "state": "at-rest"},
            {"kind": "worktree", "ref": "host/repo/live-8888", "state": "active"},
        ],
        "inbound": {
            "available": True,
            "assigned": [{"task_id": "t-1"}, {"task_id": "t-2"}],
            "owned": [{"task_id": "t-3"}],
        },
    }
    # Full ref confirms host/repo/child-9999 safe; suffix-only '9999' keeps other-9999 in needs_verification.
    plan = reports.classify_claims(
        payload, known_finalized={"host/repo/child-9999", "9999"}
    )
    assert plan["counts"]["total"] == 5
    assert plan["counts"]["inbound"] == 3
    assert plan["counts"]["safe_to_sweep"] == 2
    assert plan["counts"]["needs_verification"] == 2
    assert plan["counts"]["keep_live"] == 1
    safe_refs = {item["ref"] for item in plan["safe_to_sweep"]}
    assert safe_refs == {"org/repo#10", "host/repo/child-9999"}
    verify_refs = {item["ref"] for item in plan["needs_verification"]}
    assert verify_refs == {"org/repo#11", "other-host/repo/other-9999"}


def test_charter_ordering_accounting_modes_holds_and_concurrent_steers(tmp_path: Path) -> None:
    import threading

    db = tmp_path / "hardened.sqlite3"
    conn = schema.open_ledger(db)
    try:
        # 1) Same-second charter switching deterministically picks latest active owner.
        store.set_charter(conn, owner_worktree_id="owner-a", mode="read-only", wake_handle="w-a")
        store.set_charter(conn, owner_worktree_id="owner-b", mode="recurring-steering", wake_handle="w-b")
        assert store.get_charter(conn)["owner_worktree_id"] == "owner-b"
        store.set_charter(
            conn,
            owner_worktree_id="owner-a",
            mode="recurring-observation",
            wake_handle="w-a2",
            charter_data={"accounting_mode": "strict", "required_healthy_sweeps": 2},
        )
        assert store.get_charter(conn)["owner_worktree_id"] == "owner-a"
        assert store.get_charter(conn)["wake_handle"] == "w-a2"

        # 2) Strict default accounting resets streak on any coverage gap.
        sw_gap = store.record_sweep(
            conn,
            host_coverage={"h1": {"status": "read"}, "h2": {"status": "gap"}},
            deltas=[],
            waste_count=0,
        )
        assert sw_gap["healthy_streak"] == 0
        assert sw_gap["cadence"] == "15m"

        # Opt-in g5a_g5b mode with required_healthy_sweeps=3 relaxes only at streak 3.
        store.set_charter(
            conn,
            owner_worktree_id="owner-a",
            mode="recurring-observation",
            charter_data={"accounting_mode": "g5a_g5b", "required_healthy_sweeps": 3},
        )
        s1 = store.record_sweep(
            conn, host_coverage={"h1": {"status": "read"}, "h2": {"status": "gap"}}, deltas=[], waste_count=0
        )
        s2 = store.record_sweep(
            conn, host_coverage={"h1": {"status": "read"}, "h2": {"status": "gap"}}, deltas=[], waste_count=0
        )
        s3 = store.record_sweep(
            conn, host_coverage={"h1": {"status": "read"}, "h2": {"status": "gap"}}, deltas=[], waste_count=0
        )
        assert (s1["healthy_streak"], s2["healthy_streak"], s3["healthy_streak"]) == (1, 2, 3)
        assert s2["cadence"] == "15m"
        assert s3["cadence"] == "2h"

        # 3) Pre-registration steer & hold under short ID reconcile when worktree registers,
        #    and active holds survive later short-ID collisions.
        store.record_steer(conn, worktree_id="ef01", issue_key="stall", msg_id="m0")
        store.add_grant_hold(
            conn, grant_id="h-pre", target_or_class="ef01", kind="hold",
            verbatim_text="Hold ef01", origin_ref="op-1",
        )
        store.upsert_worktree(conn, "host-a-ef01", host="host-a", disposition="running")
        # Duplicate steer now rejected under canonical ID or short ID.
        with pytest.raises(schema.LedgerError):
            store.record_steer(conn, worktree_id="host-a-ef01", issue_key="stall", msg_id="m1")
        assert len(store.list_steers(conn, worktree_id="host-a-ef01")) == 1

        # Add colliding second worktree with same short ID 'ef01' plus an unresolved short-ID hold.
        store.upsert_worktree(conn, "host-b-ef01", host="host-b", disposition="running")
        store.add_grant_hold(
            conn, grant_id="h-ambig", target_or_class="ef01", kind="hold",
            verbatim_text="Ambiguous hold", origin_ref="op-2",
        )
        pkt_a = store.build_decision_packet(conn, "host-a-ef01")
        hold_ids_a = {g["id"] for g in pkt_a["decision_context"]["active_grants_holds"]}
        assert {"h-pre", "h-ambig"}.issubset(hold_ids_a)
    finally:
        conn.close()

    # 4) Two-connection concurrent record_steer serializes dedup via BEGIN IMMEDIATE.
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def _worker(msg: str) -> None:
        c = schema.open_ledger(db)
        try:
            barrier.wait(timeout=5.0)
            try:
                store.record_steer(c, worktree_id="host-a-ef01", issue_key="race-key", msg_id=msg)
                outcome = "ok"
            except schema.LedgerError:
                outcome = "dup"
            with lock:
                outcomes.append(outcome)
        finally:
            c.close()

    t1 = threading.Thread(target=_worker, args=("r1",))
    t2 = threading.Thread(target=_worker, args=("r2",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert sorted(outcomes) == ["dup", "ok"]


def test_powershell_safe_json_file_and_stdin_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "cli.sqlite3"
    cov_file = tmp_path / "cov.json"
    cov_file.write_text(
        json.dumps({"host-a": {"status": "read"}, "roaming-b": {"status": "paused"}}),
        encoding="utf-8",
    )
    assert cli.main(["--db", str(db), "init", "--json"]) == 0
    capsys.readouterr()

    # @file JSON argument avoids Windows cmd.exe quote stripping.
    # Under default strict accounting, a paused host counts as coverage debt (streak=0, gaps=1).
    rc = cli.main(
        [
            "--db",
            str(db),
            "sweep",
            "record",
            "--host-coverage",
            f"@{cov_file}",
            "--waste-count",
            "0",
            "--json",
        ]
    )
    assert rc == 0
    sweep = json.loads(capsys.readouterr().out)
    assert sweep["healthy_streak"] == 0
    assert sweep["coverage_gaps_count"] == 1

    # Opting into G5a/G5b split allows healthy_streak=1 while keeping paused host in coverage debt.
    assert cli.main(
        [
            "--db", str(db), "charter", "set", "owner-cli",
            "--mode", "recurring-observation",
            "--charter-json", '{"accounting_mode":"g5a_g5b"}', "--json",
        ]
    ) == 0
    capsys.readouterr()
    rc_split = cli.main(
        [
            "--db", str(db), "sweep", "record",
            "--host-coverage", f"@{cov_file}", "--waste-count", "0", "--json",
        ]
    )
    assert rc_split == 0
    sweep_split = json.loads(capsys.readouterr().out)
    assert sweep_split["healthy_streak"] == 1
    assert sweep_split["coverage_gaps_count"] == 1

    # Stdin '-' JSON argument works for --active-prs.
    monkeypatch.setattr(sys, "stdin", io.StringIO('[{"repo":"org/r","number":7,"state":"open"}]'))
    rc2 = cli.main(
        [
            "--db",
            str(db),
            "worktree",
            "upsert",
            "wt-stdin-1234",
            "--host",
            "host-a",
            "--active-prs",
            "-",
            "--json",
        ]
    )
    assert rc2 == 0
    wt = json.loads(capsys.readouterr().out)
    assert wt["active_prs"] == [{"number": 7, "repo": "org/r", "state": "open"}]

    # Byte-capped checkpoint and tracker renders strictly obey max_bytes.
    rc3 = cli.main(["--db", str(db), "checkpoint", "render", "--max-bytes", "300", "--json"])
    assert rc3 == 0
    cp = json.loads(capsys.readouterr().out)
    assert cp["bytes"] <= 300

    rc4 = cli.main(["--db", str(db), "tracker", "render", "--max-bytes", "700", "--json"])
    assert rc4 == 0
    tr = json.loads(capsys.readouterr().out)
    assert tr["bytes"] <= 700


def test_export_import_preserves_active_owner_grant_filter_and_registration_steer_race(
    tmp_path: Path,
) -> None:
    import threading

    # 1) Multi-owner export/import preserves owner-a (read-only) over owner-z (steering).
    src_conn = schema.open_ledger(tmp_path / "src.sqlite3")
    dst_conn = schema.open_ledger(tmp_path / "dst.sqlite3")
    try:
        store.set_charter(src_conn, owner_worktree_id="owner-z", mode="recurring-steering")
        store.set_charter(src_conn, owner_worktree_id="owner-a", mode="read-only")
        assert store.get_charter(src_conn)["owner_worktree_id"] == "owner-a"
        exported = reports.export_ledger(src_conn)
        assert exported["active_charter_owner"] == "owner-a"
        reports.import_ledger(dst_conn, exported)
        assert store.get_charter(dst_conn)["owner_worktree_id"] == "owner-a"
        assert store.get_charter(dst_conn)["mode"] == "read-only"

        # 2) grant list --target <short-id> finds canonicalized holds.
        store.upsert_worktree(dst_conn, "host-a-20260101-cafe", host="host-a", disposition="running")
        store.add_grant_hold(
            dst_conn, grant_id="h-cafe", target_or_class="cafe", kind="hold",
            verbatim_text="Hold cafe", origin_ref="op-3",
        )
        found = store.list_grants_holds(dst_conn, target_or_class="cafe")
        assert [g["id"] for g in found] == ["h-cafe"]

        # 2b) Re-adding an existing grant/hold ID with altered authority fields is rejected.
        with pytest.raises(schema.LedgerError, match="already exists with different authority fields"):
            store.add_grant_hold(
                dst_conn, grant_id="h-cafe", target_or_class="cafe", kind="grant",
                verbatim_text="Overwritten grant", origin_ref="op-4",
            )
        # Idempotent status update with identical authority fields is still allowed.
        reimported = store.add_grant_hold(
            dst_conn, grant_id="h-cafe", target_or_class="cafe", kind="hold",
            verbatim_text="Hold cafe", origin_ref="op-3", status="superseded", superseded_by="h-cafe-2",
        )
        assert reimported["status"] == "superseded"
        assert reimported["verbatim_text"] == "Hold cafe"
    finally:
        src_conn.close()
        dst_conn.close()

    # 3) Concurrent worktree registration + record_steer never produces duplicate open steers.
    race_db = tmp_path / "race.sqlite3"
    init_c = schema.open_ledger(race_db)
    try:
        store.record_steer(init_c, worktree_id="beef", issue_key="dup-race", msg_id="m0")
    finally:
        init_c.close()

    barrier = threading.Barrier(2)

    def _register() -> None:
        c = schema.open_ledger(race_db)
        try:
            barrier.wait(timeout=5.0)
            store.upsert_worktree(c, "host-r-beef", host="host-r", disposition="running")
        finally:
            c.close()

    def _steer() -> None:
        c = schema.open_ledger(race_db)
        try:
            barrier.wait(timeout=5.0)
            try:
                store.record_steer(c, worktree_id="host-r-beef", issue_key="dup-race", msg_id="m1")
            except schema.LedgerError:
                pass
        finally:
            c.close()

    t1 = threading.Thread(target=_register)
    t2 = threading.Thread(target=_steer)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    check_c = schema.open_ledger(race_db)
    try:
        open_steers = store.list_steers(check_c, worktree_id="host-r-beef", status="open")
        assert len(open_steers) == 1
    finally:
        check_c.close()


def test_triage_status_round_trip_filter_and_legacy_db_migration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3
    import threading

    # 1) Concurrent opens of a legacy DB lacking triage_status migrate cleanly without duplicate-column errors.
    legacy_db = tmp_path / "legacy.sqlite3"
    raw = sqlite3.connect(str(legacy_db))
    raw.executescript(
        """
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO schema_meta VALUES ('version', '1');
        CREATE TABLE worktrees (
            worktree_id TEXT PRIMARY KEY,
            short_id TEXT NOT NULL,
            host TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            charter_kind TEXT NOT NULL DEFAULT 'unknown',
            root_goal TEXT NOT NULL DEFAULT '',
            root_source TEXT NOT NULL DEFAULT 'missing',
            effort_ref TEXT NOT NULL DEFAULT '',
            delivery_bar TEXT NOT NULL DEFAULT '',
            disposition TEXT NOT NULL DEFAULT 'unknown',
            wait_class TEXT NOT NULL DEFAULT '',
            blocker TEXT NOT NULL DEFAULT '',
            active_prs_json TEXT NOT NULL DEFAULT '[]',
            last_delta_at TEXT,
            last_rampup_cursor TEXT,
            brief TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        INSERT INTO worktrees (worktree_id, short_id, host, disposition, updated_at)
        VALUES ('host-a-old-1111', '1111', 'host-a', 'dormant', '2026-01-01T00:00:00+00:00');
        """
    )
    raw.commit()
    raw.close()

    barrier = threading.Barrier(4)
    errors: list[Exception] = []
    err_lock = threading.Lock()

    def _open_concurrent() -> None:
        try:
            barrier.wait(timeout=5.0)
            c = schema.open_ledger(legacy_db)
            try:
                row = schema.row_to_worktree(schema.resolve_worktree_row(c, "1111"))
                assert row["triage_status"] == "unreviewed"
            finally:
                c.close()
        except Exception as exc:
            with err_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_open_concurrent) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert not errors, errors

    conn = schema.open_ledger(legacy_db)
    try:
        migrated = schema.row_to_worktree(schema.resolve_worktree_row(conn, "1111"))
        assert migrated["disposition"] == "dormant"
        assert migrated["triage_status"] == "unreviewed"

        # Invalid triage_status rejected cleanly.
        with pytest.raises(schema.LedgerError, match="Invalid triage_status"):
            store.upsert_worktree(conn, "host-a-old-1111", triage_status="bogus")
    finally:
        conn.close()

    # 2) CLI upsert + list --triage-status + export/import round-trip preserve lifecycle disposition.
    assert cli.main(
        [
            "--db", str(legacy_db), "worktree", "upsert", "host-a-old-1111",
            "--triage-status", "parked-superseded", "--json",
        ]
    ) == 0
    up = json.loads(capsys.readouterr().out)
    assert up["disposition"] == "dormant"
    assert up["triage_status"] == "parked-superseded"

    assert cli.main(
        [
            "--db", str(legacy_db), "worktree", "upsert", "host-a-ok-2222",
            "--host", "host-a", "--disposition", "dormant",
            "--triage-status", "aligned", "--json",
        ]
    ) == 0
    capsys.readouterr()

    assert cli.main(
        [
            "--db", str(legacy_db), "worktree", "list",
            "--triage-status", "parked-superseded", "--json",
        ]
    ) == 0
    superseded = json.loads(capsys.readouterr().out)
    assert [w["short_id"] for w in superseded] == ["1111"]

    src = schema.open_ledger(legacy_db)
    dst = schema.open_ledger(tmp_path / "reimported.sqlite3")
    try:
        payload = reports.export_ledger(src)
        reports.import_ledger(dst, payload)
        by_sid = {w["short_id"]: w for w in store.list_worktrees(dst, include_finalized=True)}
        assert by_sid["1111"]["triage_status"] == "parked-superseded"
        assert by_sid["1111"]["disposition"] == "dormant"
        assert by_sid["2222"]["triage_status"] == "aligned"
    finally:
        src.close()
        dst.close()

    # 3) Opening a reader on a migrated WAL ledger succeeds immediately while a writer holds BEGIN IMMEDIATE.
    writer = schema.open_ledger(legacy_db)
    try:
        writer.execute("BEGIN IMMEDIATE")
        reader = schema.open_ledger(legacy_db)
        try:
            rows = store.list_worktrees(reader, triage_status="aligned")
            assert [w["short_id"] for w in rows] == ["2222"]
        finally:
            reader.close()
        writer.rollback()
    finally:
        writer.close()


def test_tick_digest_above_fold_delta_cross_tz_and_full_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "tick.sqlite3"
    conn = schema.open_ledger(db)
    try:
        store.upsert_worktree(
            conn, "host-a-ok-1001", host="host-a", disposition="running",
            triage_status="aligned", brief="steady", updated_at="2026-12-16T08:00:00+00:00",
        )
        store.upsert_worktree(
            conn, "host-a-old-1002", host="host-a", disposition="dormant",
            triage_status="unreviewed", brief="legacy dormant", updated_at="2026-12-16T08:00:00+00:00",
        )
        store.upsert_thread(
            conn, thread_id="T-main", kind="main", origin="op", owner="steward",
            status="open", next_check="30m", exit_criterion="indefinite",
        )
        store.upsert_thread(
            conn, thread_id="T-soak", kind="charter", origin="op", owner="d853",
            status="open", next_check="next sweep", exit_criterion="48h clean",
        )
        store.upsert_thread(
            conn, thread_id="T-gate", kind="side-quest", origin="op", owner="operator",
            status="waiting", next_check="on reply", exit_criterion="operator decision",
        )
        store.add_grant_hold(
            conn, grant_id="h-1", target_or_class="fleet", kind="hold",
            verbatim_text="Keep hold", origin_ref="op-1", created_at="2026-12-16T08:00:00+00:00",
        )
        conn.execute("UPDATE threads SET updated_at = '2026-12-16T08:00:00+00:00'")
        conn.execute("UPDATE grants_holds SET updated_at = '2026-12-16T08:00:00+00:00'")
        # Sweep #1 recorded with local -08:00 offset (= 2026-12-16T08:30:00+00:00 UTC).
        conn.execute(
            """
            INSERT INTO sweeps (at, host_coverage_json, deltas_json, healthy_streak, coverage_gaps_count, waste_count, cadence)
            VALUES ('2026-12-16T00:30:00-08:00', '{}', '[]', 5, 0, 0, '30m')
            """
        )
        conn.commit()
        # Mutate a worktree AFTER Sweep #1 in UTC (+00:00) to verify cross-TZ delta comparison.
        store.upsert_worktree(
            conn, "host-a-bad-1003", host="host-a", disposition="waste",
            triage_status="aligned", blocker="looping", updated_at="2026-12-16T08:45:00+00:00",
        )
    finally:
        conn.close()

    # Compact default digest: strictly <= 2048 bytes, surfaces waste/open thread/unreviewed dormant + delta.
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["full"] is False
    assert res["bytes"] <= 2048
    assert res["baseline_sweep_id"] == 1
    assert res["delta_counts"]["worktrees"] == 1
    md = res["markdown"]
    assert "ALERT `1003`" in md
    assert "THREAD `T-soak`" in md
    assert "TRIAGE NEEDED (1 unreviewed dormant): `1002`" in md
    assert "THREAD `T-main`" not in md  # standing T-main stays below the fold
    assert "## Below the Fold" in md
    assert "tick digest --full" in md

    # Tight byte cap strictly enforced, and Below the Fold stays pinned when budget allows.
    assert cli.main(["--db", str(db), "tick", "digest", "--max-bytes", "350", "--json"]) == 0
    tight = json.loads(capsys.readouterr().out)
    assert tight["bytes"] <= 350

    assert cli.main(["--db", str(db), "tick", "digest", "--max-bytes", "700", "--json"]) == 0
    pinned = json.loads(capsys.readouterr().out)
    assert pinned["bytes"] <= 700
    assert "## Below the Fold" in pinned["markdown"]

    # Full on-demand audit includes waiting threads, T-main, holds, and all non-finalized worktrees.
    assert cli.main(["--db", str(db), "tick", "digest", "--full", "--json"]) == 0
    full_res = json.loads(capsys.readouterr().out)
    assert full_res["full"] is True
    assert full_res["max_bytes"] is None
    assert "T-gate" in full_res["markdown"]
    assert "T-main" in full_res["markdown"]
    assert "`h-1`" in full_res["markdown"]
    assert "`1001`" in full_res["markdown"]

    # Unknown --since-sweep exits non-zero cleanly.
    assert cli.main(["--db", str(db), "tick", "digest", "--since-sweep", "999"]) == 2
    capsys.readouterr()


def test_tick_digest_review_regressions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "tick_regressions.sqlite3"
    conn = schema.open_ledger(db)
    try:
        # 1) Ambiguous short_id across two hosts -> canonical worktree_id must be surfaced.
        store.upsert_worktree(
            conn, "host-a-alpha-abcd", host="host-a", disposition="waste",
            triage_status="aligned", blocker="looping on host-a",
            updated_at="2026-12-16T09:00:00+00:00",
        )
        store.upsert_worktree(
            conn, "host-b-beta-abcd", host="host-b", disposition="dormant",
            triage_status="unreviewed", brief="dormant on host-b",
            updated_at="2026-12-16T09:00:00+00:00",
        )
        # 2) Long multiline hold & thread exit criterion with pipes and punctuation (for --full verbatim check).
        long_hold = (
            "NEVER touch host-a | host-b without explicit approval.\n"
            "Exceptions:\n"
            "- Read-only probes (`status` | `list`) only\n"
            "- Wait until 2026-12-20T00:00:00-08:00 & confirm with operator " + ("x" * 140)
        )
        long_exit = (
            "Exit only when ALL conditions hold:\n"
            "1. Soak >= 48h | zero waste events\n"
            "2. Operator confirms sign-off & closes tracker " + ("y" * 140)
        )
        long_next = "After soak check 2026-12-18T00:00:00-08:00 | verify logs & metrics " + ("n" * 80)
        long_blocker = "Detailed blocker resolution steps: verify PR #1 | check host-a & host-b " + ("b" * 130)
        store.add_grant_hold(
            conn, grant_id="h-multiline", target_or_class="fleet", kind="hold",
            verbatim_text=long_hold, origin_ref="op-2", created_at="2026-12-16T09:00:00+00:00",
        )
        store.upsert_thread(
            conn, thread_id="T-multiline", kind="charter", origin="op", owner="steward",
            status="open", next_check=long_next, exit_criterion=long_exit,
        )
        store.upsert_worktree(
            conn, "host-b-beta-abcd", blocker=long_blocker, updated_at="2026-12-16T09:00:00+00:00",
        )
        conn.execute("UPDATE grants_holds SET updated_at = '2026-12-16T09:00:00+00:00'")
        conn.execute("UPDATE threads SET updated_at = '2026-12-16T09:00:00+00:00'")
        # Sweep #1 at 09:30:00Z
        conn.execute(
            """
            INSERT INTO sweeps (at, host_coverage_json, deltas_json, healthy_streak, coverage_gaps_count, waste_count, cadence)
            VALUES ('2026-12-16T09:30:00+00:00', '{}', '[]', 2, 0, 0, '30m')
            """
        )
        conn.commit()

        # 3) Same-second mutations immediately after Sweep #1 (all 4 entity types).
        store.upsert_worktree(
            conn, "host-a-alpha-abcd", disposition="waste", blocker="still looping",
            updated_at="2026-12-16T09:30:00+00:00",
        )
        store.upsert_thread(
            conn, thread_id="T-same-sec", kind="one-shot", origin="op", owner="steward",
            status="open", next_check="now", exit_criterion="done",
        )
        conn.execute(
            "UPDATE threads SET updated_at = '2026-12-16T09:30:00+00:00' WHERE id = 'T-same-sec'"
        )
        store.add_grant_hold(
            conn, grant_id="g-same-sec", target_or_class="fleet", kind="directive",
            verbatim_text="Same-second directive", origin_ref="op-3",
            created_at="2026-12-16T09:30:00+00:00",
        )
        conn.execute(
            "UPDATE grants_holds SET updated_at = '2026-12-16T09:30:00+00:00' WHERE id = 'g-same-sec'"
        )
        st = store.record_steer(
            conn, worktree_id="host-a-alpha-abcd", issue_key="loop-fix",
            sent_at="2026-12-16T09:30:00+00:00",
        )
        # 4) Adopt the steer BEFORE the next tick -> absent from Attention, present in Delta with status!
        store.update_steer(conn, st["id"], status="adopted", delivery_stage="adopted")
        conn.commit()
    finally:
        conn.close()

    # Check compact digest: same-second writes surfaced, adopted steer in delta (not attention),
    # canonical IDs on short_id collision, targeted lookup + labeled bulk views in footer.
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    md = res["markdown"]
    assert res["baseline_valid"] is True
    assert res["delta_counts"] == {"worktrees": 1, "threads": 1, "grants_holds": 1, "steers": 1}
    assert "ALERT `host-a-alpha-abcd`" in md
    assert "TRIAGE NEEDED (1 unreviewed dormant): `host-b-beta-abcd`" in md
    assert "WT `host-a-alpha-abcd`" in md
    assert "[same-second; possible change]" in md
    assert f"STEER #{st['id']} `host-a-alpha-abcd` [loop-fix] -> `adopted`" in md
    # Adopted steer must NOT show under Attention.
    attention_section = md.split("## Change From Last Time")[0]
    assert f"STEER #{st['id']}" not in attention_section
    assert "Targeted lookup: `worktree get <worktree_id>`" in md
    assert "Bulk views:" in md

    # 5) Tight-cap regression: drill-down commands survive even under heavy alerts and tight --max-bytes.
    conn = schema.open_ledger(db)
    try:
        for i in range(12):
            store.upsert_worktree(
                conn, f"host-c-noise-{2000 + i:04x}", host="host-c", disposition="waste",
                triage_status="aligned", blocker=f"noisy alert number {i} with plenty of detail",
                updated_at="2026-12-16T09:35:00+00:00",
            )
    finally:
        conn.close()

    for cap in (256, 350, 500):
        assert cli.main(["--db", str(db), "tick", "digest", "--max-bytes", str(cap), "--json"]) == 0
        tight = json.loads(capsys.readouterr().out)
        assert tight["bytes"] <= cap
        assert "worktree get <worktree_id>" in tight["markdown"]
        assert "tick digest --full" in tight["markdown"]

    # 6) --full preserves full unclipped verbatim holds, thread next_check/exit criteria, and worktree details.
    assert cli.main(["--db", str(db), "tick", "digest", "--full", "--json"]) == 0
    full_res = json.loads(capsys.readouterr().out)
    assert long_hold in full_res["markdown"]
    assert long_exit in full_res["markdown"]
    assert long_next in full_res["markdown"]
    assert long_blocker in full_res["markdown"]
    assert "`host-a-alpha-abcd`" in full_res["markdown"]
    assert "`host-b-beta-abcd`" in full_res["markdown"]

    # 7) Invalid baseline sweep timestamp reports explicit warning instead of "No changes detected".
    conn = schema.open_ledger(db)
    try:
        conn.execute(
            """
            INSERT INTO sweeps (at, host_coverage_json, deltas_json, healthy_streak, coverage_gaps_count, waste_count, cadence)
            VALUES ('not-a-valid-timestamp', '{}', '[]', 0, 0, 0, '15m')
            """
        )
        conn.commit()
    finally:
        conn.close()

    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    bad_base = json.loads(capsys.readouterr().out)
    assert bad_base["baseline_valid"] is False
    assert "No changes detected" not in bad_base["markdown"]
    assert "unparseable timestamp" in bad_base["markdown"] or "invalid timestamp" in bad_base["markdown"].lower()

    # 8) Out-of-range --since-sweep (overflows SQLite signed int64 or <= 0) returns exit-2 cleanly.
    for bad_id in ("0", "-1", "9223372036854775808"):
        assert cli.main(["--db", str(db), "tick", "digest", "--since-sweep", bad_id]) == 2
        capsys.readouterr()

    # 9) Heavy alert backlog still reserves sweep summary + first actual change + footer at default cap,
    # and a steer sent BEFORE the baseline but adopted AFTER it appears in the delta.
    backlog_db = tmp_path / "tick_backlog.sqlite3"
    conn = schema.open_ledger(backlog_db)
    try:
        pre_st = store.record_steer(
            conn, worktree_id="host-a-old-0001", issue_key="pre-base-steer",
            sent_at="2026-12-16T08:00:00+00:00",
        )
        for i in range(25):
            store.upsert_worktree(
                conn, f"host-a-alert-{3000 + i:04x}", host="host-a", disposition="waste",
                triage_status="aligned", blocker=f"persistent backlog alert #{i} with long diagnostic context",
                updated_at="2026-12-16T08:00:00+00:00",
            )
        conn.execute(
            """
            INSERT INTO sweeps (at, host_coverage_json, deltas_json, healthy_streak, coverage_gaps_count, waste_count, cadence)
            VALUES ('2026-12-16T08:30:00+00:00', '{}', '[]', 7, 1, 25, '15m')
            """
        )
        conn.commit()
        # Adopt pre-baseline steer AFTER sweep #1, and add a new hold change.
        store.update_steer(
            conn, pre_st["id"], status="adopted", delivery_stage="adopted",
            adopted_at="2026-12-16T08:40:00+00:00",
        )
        store.add_grant_hold(
            conn, grant_id="h-new-change", target_or_class="fleet", kind="hold",
            verbatim_text="New post-sweep hold", origin_ref="op-4",
            created_at="2026-12-16T08:45:00+00:00",
        )
        conn.execute("UPDATE grants_holds SET updated_at = '2026-12-16T08:45:00+00:00' WHERE id = 'h-new-change'")
        conn.commit()
    finally:
        conn.close()

    assert cli.main(["--db", str(backlog_db), "tick", "digest", "--json"]) == 0
    bk = json.loads(capsys.readouterr().out)
    assert bk["bytes"] <= 2000
    assert bk["delta_counts"]["grants_holds"] == 1
    assert bk["delta_counts"]["steers"] == 1
    assert "## Change From Last Time" in bk["markdown"]
    assert "Sweep #1" in bk["markdown"]
    assert "G5a streak=7" in bk["markdown"]
    assert "HOLD `h-new-change`" in bk["markdown"]
    assert "## Below the Fold" in bk["markdown"]

    # 10) Shadowed short_id (another row's canonical worktree_id equals this row's short_id)
    # surfaces the canonical worktree_id so `worktree get <handle>` resolves to the alerted row,
    # and UTC-conversion OverflowError baseline timestamp yields invalid-baseline warning cleanly.
    edge_db = tmp_path / "tick_edges.sqlite3"
    conn = schema.open_ledger(edge_db)
    try:
        store.upsert_worktree(
            conn, "1234", short_id="9999", host="host-a", disposition="running",
            triage_status="aligned", brief="canonical 1234", updated_at="2026-12-16T08:00:00+00:00",
        )
        store.upsert_worktree(
            conn, "host-a-1234", short_id="1234", host="host-a", disposition="waste",
            triage_status="aligned", blocker="shadowed alert", updated_at="2026-12-16T08:00:00+00:00",
        )
        conn.execute(
            """
            INSERT INTO sweeps (at, host_coverage_json, deltas_json, healthy_streak, coverage_gaps_count, waste_count, cadence)
            VALUES ('0001-01-01T00:00:00+01:00', '{}', '[]', 0, 0, 1, '15m')
            """
        )
        conn.commit()
        # Verify delta queries use B-tree index range scans (no full-table SCAN).
        for sql, params in (
            ("SELECT id FROM threads WHERE updated_at >= ? OR updated_at < '0'", ("2026-12-15",)),
            ("SELECT id FROM grants_holds WHERE updated_at >= ? OR updated_at < '0'", ("2026-12-15",)),
            (
                "SELECT worktree_id FROM worktrees WHERE updated_at >= ? OR updated_at < '0' "
                "UNION SELECT worktree_id FROM worktrees WHERE last_delta_at >= ? OR last_delta_at < '0'",
                ("2026-12-15", "2026-12-15"),
            ),
            (
                "SELECT id FROM steers WHERE sent_at >= ? OR sent_at < '0' "
                "UNION SELECT id FROM steers WHERE adopted_at >= ? OR adopted_at < '0'",
                ("2026-12-15", "2026-12-15"),
            ),
            (
                "SELECT lower(short_id) FROM worktrees WHERE lower(short_id) IN (?) GROUP BY lower(short_id) HAVING COUNT(*) > 1",
                ("1234",),
            ),
            ("SELECT worktree_id FROM worktrees WHERE worktree_id IN (?)", ("1234",)),
        ):
            plan = " ".join(str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall())
            assert "USING INDEX" in plan or "USING COVERING INDEX" in plan, plan
            assert "SCAN " not in plan, plan
    finally:
        conn.close()

    assert cli.main(["--db", str(edge_db), "tick", "digest", "--json"]) == 0
    edge = json.loads(capsys.readouterr().out)
    assert edge["baseline_valid"] is False
    assert "ALERT `host-a-1234`" in edge["markdown"]
    conn = schema.open_ledger(edge_db)
    try:
        resolved = schema.resolve_worktree_row(conn, "host-a-1234")
        assert resolved["worktree_id"] == "host-a-1234"
    finally:
        conn.close()

    # 11) Imported timestamps with leading whitespace still surface in indexed delta queries.
    ws_db = tmp_path / "tick_import_ws.sqlite3"
    conn = schema.open_ledger(ws_db)
    try:
        reports.import_ledger(
            conn,
            {
                "sweeps": [
                    {
                        "at": "2026-12-16T08:30:00+00:00",
                        "host_coverage": {"host-a": "read"},
                        "deltas": [],
                        "healthy_streak": 1,
                        "coverage_gaps_count": 0,
                        "waste_count": 0,
                        "cadence": "30m",
                    }
                ],
                "worktrees": [
                    {
                        "worktree_id": "host-a-ws-4321",
                        "short_id": "4321",
                        "host": "host-a",
                        "disposition": "running",
                        "triage_status": "aligned",
                        "brief": "imported with leading space",
                        "updated_at": " 2026-12-16T08:45:00+00:00",
                    }
                ],
                "threads": [
                    {
                        "id": "T-ws",
                        "kind": "one-shot",
                        "origin": "op",
                        "owner": "steward",
                        "status": "open",
                        "next_check": "now",
                        "exit_criterion": "done",
                    }
                ],
            },
        )
        # import_ledger preserves worktrees.updated_at, while upsert_thread stamps utc_now();
        # seed the legacy leading-whitespace thread timestamp explicitly and assert both persisted.
        conn.execute(
            "UPDATE threads SET updated_at = ' 2026-12-16T08:46:00+00:00' WHERE id = 'T-ws'"
        )
        conn.commit()
        wt_ts = conn.execute(
            "SELECT updated_at FROM worktrees WHERE worktree_id = 'host-a-ws-4321'"
        ).fetchone()[0]
        th_ts = conn.execute("SELECT updated_at FROM threads WHERE id = 'T-ws'").fetchone()[0]
        assert str(wt_ts).startswith(" "), wt_ts
        assert str(th_ts).startswith(" "), th_ts
    finally:
        conn.close()

    assert cli.main(["--db", str(ws_db), "tick", "digest", "--json"]) == 0
    ws_res = json.loads(capsys.readouterr().out)
    assert ws_res["delta_counts"]["worktrees"] == 1
    assert ws_res["delta_counts"]["threads"] == 1
    assert "WT `4321`" in ws_res["markdown"]
    assert "THREAD `T-ws`" in ws_res["markdown"]

    # 12) Missing --db path fails cleanly via mode=rw without creating a fresh database or parent dir.
    missing_db = tmp_path / "nonexistent_dir" / "typo.sqlite3"
    assert cli.main(["--db", str(missing_db), "tick", "digest"]) == 1
    err = capsys.readouterr().err
    assert "Unable to open ledger database" in err
    assert not missing_db.exists()
    assert not missing_db.parent.exists()


def test_tick_digest_surfaces_rotation_ready_and_recheck_waits_above_threads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "rotation_ready.sqlite3"
    conn = schema.open_ledger(db)
    try:
        store.upsert_worktree(
            conn, "host-a-wt-1111", host="host-a", disposition="required_wait",
            triage_status="aligned", blocker="", brief="clean milestone ready for next slice",
        )
        store.upsert_worktree(
            conn, "host-b-wt-2222", host="host-b", disposition="dormant",
            triage_status="aligned", blocker="", brief="dormant aligned candidate",
        )
        store.upsert_worktree(
            conn, "host-a-wt-3333", host="host-a", disposition="required_wait",
            triage_status="aligned", blocker="awaiting promotion", brief="waiting on gate",
        )
        store.upsert_worktree(
            conn, "host-b-wt-4444", host="host-b", disposition="required_wait",
            triage_status="unreviewed", blocker="", brief="unreviewed waiting worktree",
        )
        # Seed many open threads so compact 2 KB cap would clip anything placed after threads.
        for i in range(18):
            store.upsert_thread(
                conn, thread_id=f"T-busy-{i:02d}", kind="charter", origin="op", owner="steward",
                status="open", next_check=f"Check ongoing thread item {i}", exit_criterion="done",
            )
        conn.commit()
    finally:
        conn.close()

    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    md = res["markdown"]
    assert res["below_fold"]["rotation_ready"] == 2
    assert res["below_fold"]["recheck_waits"] == 1
    assert "ROTATE READY (2 aligned inactive, no blocker): `1111` (host-a), `2222` (host-b)" in md
    assert "RECHECK WAITS (1 aligned required_wait): `3333`" in md
    assert "TRIAGE NEEDED (1 unreviewed waiting): `4444`" in md
    assert md.index("ROTATE READY") < md.index("TRIAGE NEEDED (1 unreviewed waiting)") < md.index("THREAD `T-busy-00`")
    assert cli.main(["--db", str(db), "tick", "digest", "--full", "--json"]) == 0
    full_md = json.loads(capsys.readouterr().out)["markdown"]
    assert "TRIAGE NEEDED (1 unreviewed waiting): `4444`" in full_md


def test_cycle_out_dependency_graph_solver_and_critical_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "deps.sqlite3"
    conn = schema.open_ledger(db)
    try:
        store.upsert_worktree(
            conn, "host-a-wt-aaaa", host="host-a", disposition="running", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-bbbb", host="host-a", disposition="running", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-cccc", host="host-a", disposition="running", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-dddd", host="host-a", disposition="running", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-eeee", host="host-a", disposition="required_wait", triage_status="aligned",
            blocker="legacy prose wait",
        )
        store.add_grant_hold(
            conn, grant_id="hold-promo", target_or_class="fleet", kind="hold",
            verbatim_text="Hold deploy", origin_ref="op-1", status="lifted",
        )
        conn.commit()
    finally:
        conn.close()

    # 1) Non-FINAL cycle-out without deps returns worktree straight to dormant queue, preserving triage_status.
    assert cli.main(["--db", str(db), "worktree", "cycle-out", "aaaa", "--brief", "slice 1 merged", "--json"]) == 0
    co_a = json.loads(capsys.readouterr().out)
    assert co_a["outcome"] == "requeued"
    assert co_a["worktree"]["disposition"] == "dormant"
    assert co_a["worktree"]["triage_status"] == "aligned"
    assert co_a["worktree"]["blocker"] == ""

    # 2) Cycle-out WITH deps parks in required_wait with structured edges; cccc depends on bbbb which depends on aaaa.
    assert cli.main([
        "--db", str(db), "worktree", "cycle-out", "bbbb",
        "--dep", "worktree:aaaa", "--dep-desc", "needs aaaa schema", "--json",
    ]) == 0
    co_b = json.loads(capsys.readouterr().out)
    assert co_b["outcome"] == "parked_with_dependencies"
    assert co_b["worktree"]["disposition"] == "required_wait"

    assert cli.main([
        "--db", str(db), "worktree", "cycle-out", "cccc",
        "--dep", "worktree:bbbb", "--json",
    ]) == 0
    capsys.readouterr()

    # 3) Time deadline + lifted operator hold auto-satisfy via `dep solve --apply`.
    assert cli.main([
        "--db", str(db), "worktree", "cycle-out", "dddd",
        "--dep", "time:2026-12-18T09:00:00Z",
        "--dep", "operator:hold-promo",
        "--json",
    ]) == 0
    capsys.readouterr()

    # Before --apply, tick digest surfaces DEP UNBLOCKED for dddd and ranks aaaa with `unlocks 2`.
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    dig = json.loads(capsys.readouterr().out)
    md = dig["markdown"]
    assert "DEP UNBLOCKED (1 ready" in md
    assert "`dddd`" in md
    assert "`aaaa` (host-a, unlocks 2)" in md
    assert dig["below_fold"]["unstructured_waits"] == 1

    # Apply solver: dddd becomes dormant, aaaa leads ready_queue ahead of dddd due to blocks_count=2 > 0.
    assert cli.main(["--db", str(db), "dep", "solve", "--now", "2026-12-18T10:00:00Z", "--apply", "--json"]) == 0
    solved = json.loads(capsys.readouterr().out)
    assert len(solved["auto_satisfied"]) == 2
    assert [u["short_id"] for u in solved["unblocked_worktrees"]] == ["dddd"]
    assert solved["ready_queue"][0]["short_id"] == "aaaa"
    assert solved["ready_queue"][0]["blocks_count"] == 2
    assert solved["ready_queue"][1]["short_id"] == "dddd"

    # 4) Cycle detection catches A -> C -> B -> A.
    assert cli.main(["--db", str(db), "dep", "add", "aaaa", "--kind", "worktree", "--ref", "cccc", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    cyc_md = json.loads(capsys.readouterr().out)["markdown"]
    assert "CYCLE ALERT:" in cyc_md


def test_sync_fleet_state_pr_actions_and_4h_guidance_freshness(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "sync.sqlite3"
    conn = schema.open_ledger(db)
    try:
        store.set_charter(
            conn, owner_worktree_id="steward-0001", mode="recurring-steering", posture="relentless",
        )
        store.upsert_worktree(
            conn, "host-b-wt-1001", host="host-b", disposition="required_wait",
            triage_status="aligned", brief="old brief",
        )
        store.upsert_worktree(
            conn, "host-b-wt-up01", host="host-b", disposition="running",
            triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-b-wt-dn02", host="host-b", disposition="required_wait",
            triage_status="aligned", blocker="waiting on up01",
        )
        conn.commit()
    finally:
        conn.close()

    assert cli.main(["--db", str(db), "dep", "add", "dn02", "--kind", "worktree", "--ref", "up01", "--json"]) == 0
    capsys.readouterr()

    # Before sync & guidance record, charter-backed tick digest flags both STALE GUIDANCE and STALE FLEET SYNC.
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    pre_md = json.loads(capsys.readouterr().out)["markdown"]
    assert "STALE GUIDANCE:" in pre_md
    assert "STALE FLEET SYNC:" in pre_md

    # Sync from live bridge fleet + worktrees cache:
    # - 1001 is actually running with PR #101 in changes_requested
    # - up01 finalized -> auto-unblocks dn02
    # - new dormant worktree 2002 discovered with merge_ready PR #202
    bridge_file = tmp_path / "bridge.json"
    bridge_file.write_text(json.dumps({
        "bridges": [
            {
                "worktree_id": "host-b-wt-1001",
                "machine": "host-b",
                "project": "demo-repo",
                "status": "running",
                "live": True,
                "title": "Dispatch review recovery",
                "disposition": {"activity": "PR #101 awaiting author"},
            },
            {
                "worktree_id": "host-b-wt-2002",
                "machine": "host-b",
                "project": "demo-repo",
                "status": "dormant",
                "live": False,
                "title": "Federation collections",
                "disposition": {"activity": "PR #202 checks green"},
            },
        ],
    }), encoding="utf-8")

    wt_file = tmp_path / "wt.json"
    wt_file.write_text(json.dumps({
        "worktrees": [
            {
                "id": "host-b-wt-1001",
                "execution_machine": "host-b",
                "repo": "demo-repo",
                "status": "active",
                "state": "active",
                "pr": {"repo": "org/demo-repo", "number": 101, "state": "open", "review_state": "changes_requested"},
            },
            {
                "id": "host-b-wt-up01",
                "execution_machine": "host-b",
                "repo": "demo-repo",
                "status": "finalized",
                "state": "finalized",
            },
            {
                "id": "host-b-wt-2002",
                "execution_machine": "host-b",
                "repo": "demo-repo",
                "status": "active",
                "state": "idle",
                "pr": {"repo": "org/upstream-repo", "number": 202, "state": "open", "merge_ready": True},
            },
        ],
    }), encoding="utf-8")

    assert cli.main([
        "--db", str(db), "sync",
        "--bridge-fleet", str(bridge_file),
        "--worktrees-fleet", str(wt_file),
        "--json",
    ]) == 0
    sy = json.loads(capsys.readouterr().out)
    assert "host-b-wt-2002" in sy["inserted"]
    assert "host-b-wt-up01" in sy["newly_finalized"]
    assert [u["short_id"] for u in sy["dependency_solver"]["unblocked_worktrees"]] == ["dn02"]

    # Record fresh guidance -> clears STALE GUIDANCE; PR NEEDS ACTION surfaces both #101 and #202.
    assert cli.main([
        "--db", str(db), "guidance", "record",
        "--worktree-head", "abc1234", "--behind", "0", "--plugin-ref", "dev@2026-12-18",
        "--re-read", "AGENTS.md", "--json",
    ]) == 0
    capsys.readouterr()

    assert cli.main(["--db", str(db), "guidance", "check", "--max-age-hours", "4", "--json"]) == 0
    chk = json.loads(capsys.readouterr().out)
    assert chk["fresh"] is True

    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    post_md = json.loads(capsys.readouterr().out)["markdown"]
    assert "STALE GUIDANCE:" not in post_md
    assert "STALE FLEET SYNC:" not in post_md
    assert "PR NEEDS ACTION (2):" in post_md
    assert "101 (changes_requested)" in post_md
    assert "202 (merge_ready)" in post_md
    assert "ROTATE READY (1 aligned inactive, no blocker): `dn02` (host-b)" in post_md

    # Live plugin split-brain check: installed older than promoted fails guidance check (exit 1).
    import os
    inst_dir = tmp_path / "installed"
    prom_dir = tmp_path / "promoted"
    inst_dir.mkdir()
    prom_dir.mkdir()
    f_old = inst_dir / "SKILL.md"
    f_new = prom_dir / "SKILL.md"
    f_old.write_text("old", encoding="utf-8")
    f_new.write_text("new", encoding="utf-8")
    os.utime(f_old, (1700000000, 1700000000))
    os.utime(f_new, (1700005000, 1700005000))
    assert cli.main([
        "--db", str(db), "guidance", "check",
        "--installed-plugin-dir", str(inst_dir),
        "--promoted-plugin-dir", str(prom_dir),
        "--json",
    ]) == 1
    drift = json.loads(capsys.readouterr().out)
    assert drift["fresh"] is False
    assert drift["live_plugin_drift"] is True


def test_review_hardening_agents_envelope_tristate_export_import_and_pr_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "hardening.sqlite3"
    conn = schema.open_ledger(db)
    try:
        store.set_charter(conn, owner_worktree_id="steward-0001", mode="recurring-steering")
        store.upsert_worktree(
            conn, "host-a-wt-live1", host="host-a", disposition="running", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-fin01", host="host-a", disposition="finalized", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-wait1", host="host-a", disposition="running", triage_status="aligned",
        )
        store.upsert_worktree(
            conn, "host-a-wt-amb1", host="host-a", disposition="running", triage_status="aligned",
            active_prs=[{"repo": "org/repo-a", "number": 42, "state": "open"}],
        )
        store.upsert_worktree(
            conn, "host-a-wt-amb2", host="host-a", disposition="running", triage_status="aligned",
            active_prs=[{"repo": "org/repo-b", "number": 42, "state": "merged"}],
        )
        conn.commit()
    finally:
        conn.close()

    # 1) Ambiguous bare PR #42 across two repos must NOT auto-satisfy `pr:42`.
    assert cli.main([
        "--db", str(db), "worktree", "cycle-out", "wait1", "--dep", "pr:42", "--json",
    ]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "dep", "solve", "--apply", "--json"]) == 0
    sol_amb = json.loads(capsys.readouterr().out)
    assert sol_amb["auto_satisfied"] == []
    assert sol_amb["unblocked_worktrees"] == []

    # 2) `dep resolve` immediately requeues a required_wait worktree when last open dep clears.
    assert cli.main([
        "--db", str(db), "dep", "resolve", "--worktree", "wait1", "--kind", "pr", "--ref", "42", "--json",
    ]) == 0
    res_dep = json.loads(capsys.readouterr().out)
    assert res_dep["requeued_worktrees"] == ["host-a-wt-wait1"]

    # 3) `dep add` on an aligned dormant worktree removes it from ROTATE READY in tick digest.
    assert cli.main([
        "--db", str(db), "dep", "add", "wait1", "--kind", "worktree", "--ref", "host-a-wt-unseen", "--json",
    ]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    dig_md = json.loads(capsys.readouterr().out)["markdown"]
    assert "`wait1` (host-a)" not in dig_md

    # 4) Export/import round-trips worktree_dependencies (open and resolved).
    assert cli.main(["--db", str(db), "export"]) == 0
    export_path = tmp_path / "exp.json"
    export_path.write_text(capsys.readouterr().out, encoding="utf-8")
    db2 = tmp_path / "restored.sqlite3"
    assert cli.main(["--db", str(db2), "import", str(export_path), "--json"]) == 0
    imp_res = json.loads(capsys.readouterr().out)
    assert imp_res["worktree_dependencies"] == 2

    # 5) Sync handles:
    #    - `/api/v1/fleet-snapshot` `agents` envelope
    #    - derived git `state="completed"` does NOT finalize active-lifecycle worktrees
    #    - `status="retained", live=null` (unknown) does NOT demote running `live1`
    #    - finalized `fin01` with live session does NOT oscillate back to running
    #    - unseen referenced upstream `host-a-wt-unseen` finalized -> unblocks `wait1`
    #    - `prs` history + `--pr-status` enrichment with `PR gate` + `maintainer-approval` green
    snap_file = tmp_path / "snapshot.json"
    snap_file.write_text(json.dumps({
        "source": "fleet-snapshot",
        "inventory_freshness": "fresh",
        "agents": [
            {"worktree_id": "host-a-wt-fin01", "machine": "host-a", "repo": "demo", "state": "live"},
            {"worktree_id": "host-a-wt-snap1", "machine": "host-a", "repo": "demo", "state": "dormant", "open_prs": ["org/demo#55"]},
        ],
    }), encoding="utf-8")
    wt_file = tmp_path / "wt2.json"
    wt_file.write_text(json.dumps({
        "worktrees": [
            {"id": "host-a-wt-live1", "execution_machine": "host-a", "repo": "demo", "status": "active", "state": "completed", "session_lock_live": True},
            {"id": "host-a-wt-unseen", "execution_machine": "host-a", "repo": "demo", "status": "finalized", "state": "finalized"},
        ],
    }), encoding="utf-8")
    pr_file = tmp_path / "pr_status.json"
    pr_file.write_text(json.dumps([
        {
            "repo": "org/demo",
            "number": 55,
            "state": "OPEN",
            "reviewDecision": "",
            "merge": {"ready_for_direct_merge": True},
            "statusCheckRollup": [
                {"name": "PR gate (required check)", "conclusion": "SUCCESS"},
                {"context": "maintainer-approval", "state": "SUCCESS"},
            ],
        }
    ]), encoding="utf-8")
    assert cli.main([
        "--db", str(db), "sync",
        "--bridge-fleet", str(snap_file),
        "--worktrees-fleet", str(wt_file),
        "--pr-status", str(pr_file),
        "--json",
    ]) == 0
    sy = json.loads(capsys.readouterr().out)
    assert "host-a-wt-snap1" in sy["inserted"]
    assert "host-a-wt-unseen" in sy["newly_finalized"]

    # Verify live1 stayed running (not finalized by derived 'completed') and fin01 stayed finalized.
    assert cli.main(["--db", str(db), "worktree", "get", "live1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["disposition"] == "running"
    assert cli.main(["--db", str(db), "worktree", "get", "fin01", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["disposition"] == "finalized"

    # PR #55 enriched as merge_ready via provider merge.ready_for_direct_merge=True.
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    final_md = json.loads(capsys.readouterr().out)["markdown"]
    assert "org/demo#55 (merge_ready)" in final_md

    # Successive sync with explicit merge_ready=False clears stale merge_ready flag.
    pr_clear = tmp_path / "pr_clear.json"
    pr_clear.write_text(json.dumps([
        {"repo": "org/demo", "number": 55, "state": "OPEN", "review_state": "", "merge_ready": False}
    ]), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(pr_clear), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "tick", "digest", "--json"]) == 0
    assert "org/demo#55 (merge_ready)" not in json.loads(capsys.readouterr().out)["markdown"]

    # Unregistered bare 4-char short ID in dep add is rejected.
    assert cli.main(["--db", str(db), "dep", "add", "live1", "--kind", "worktree", "--ref", "beef", "--json"]) == 2
    capsys.readouterr()

    # Existing merged PR is NOT regressed back to open by a stale cached host roster or bare PR string.
    assert cli.main([
        "--db", str(db), "worktree", "upsert", "host-a-wt-merged1", "--host", "host-a",
        "--disposition", "running", "--active-prs", '[{"repo":"org/demo","number":77,"state":"merged"}]', "--json",
    ]) == 0
    capsys.readouterr()
    stale_regress = tmp_path / "stale_regress.json"
    stale_regress.write_text(json.dumps({
        "hosts": [
            {
                "machine": "host-a",
                "reachable": True,
                "availability": {"status": "stale"},
                "worktrees": [
                    {
                        "id": "host-a-wt-merged1",
                        "execution_machine": "host-a",
                        "repo": "demo",
                        "status": "active",
                        "state": "idle",
                        "pr": {"repo": "org/demo", "number": 77, "state": "open"},
                    }
                ],
            }
        ]
    }), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--worktrees-fleet", str(stale_regress), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-merged1", "--json"]) == 0
    wt_m = json.loads(capsys.readouterr().out)
    assert wt_m["active_prs"][0]["state"] == "merged"
    assert wt_m["disposition"] == "running"

    # 6) All-unreachable sync does NOT advance last_fleet_sync_at.
    unreach_db = tmp_path / "unreach.sqlite3"
    assert cli.main(["--db", str(unreach_db), "charter", "set", "steward-0001", "--mode", "recurring-steering", "--json"]) == 0
    capsys.readouterr()
    unreach_file = tmp_path / "unreach.json"
    unreach_file.write_text(json.dumps({"bridges": [], "fleet_summary": {"reachable_count": 0}, "unreachable_hosts": ["h1"]}), encoding="utf-8")
    assert cli.main(["--db", str(unreach_db), "sync", "--bridge-fleet", str(unreach_file), "--json"]) == 0
    u_res = json.loads(capsys.readouterr().out)
    assert u_res["synced_at"] is None
    assert cli.main(["--db", str(unreach_db), "tick", "digest", "--json"]) == 0
    assert "STALE FLEET SYNC:" in json.loads(capsys.readouterr().out)["markdown"]

    # 7) Reachable-but-stale empty-roster host does NOT count as usable or advance last_fleet_sync_at.
    stale_wt_file = tmp_path / "stale_fleet.json"
    stale_wt_file.write_text(json.dumps({
        "hosts": [
            {
                "machine": "host-stale",
                "reachable": True,
                "availability": {"status": "stale"},
                "projection": {"observed_at": "2026-12-18T01:00:00Z", "freshness": {"status": "stale"}},
                "worktrees": [],
            }
        ]
    }), encoding="utf-8")
    assert cli.main(["--db", str(unreach_db), "sync", "--worktrees-fleet", str(stale_wt_file), "--json"]) == 0
    s_res = json.loads(capsys.readouterr().out)
    assert s_res["synced_at"] is None
    assert s_res["sources"][0]["stale_hosts"] == ["host-stale"]
    assert cli.main(["--db", str(unreach_db), "tick", "digest", "--json"]) == 0
    assert "STALE FLEET SYNC:" in json.loads(capsys.readouterr().out)["markdown"]

    # 8) Head SHA change clears stale head-specific PR flags; pr-status `live` block + per-reviewer latest review + repo-less match.
    assert cli.main([
        "--db", str(db), "worktree", "upsert", "host-a-wt-head1", "--host", "host-a",
        "--disposition", "running",
        "--active-prs", '[{"repo":"org/demo","number":88,"state":"open","head_sha":"aaa111","merge_ready":true,"review_state":"approved"}]',
        "--json",
    ]) == 0
    capsys.readouterr()
    head_bump = tmp_path / "head_bump.json"
    head_bump.write_text(json.dumps({
        "worktrees": [{"id": "host-a-wt-head1", "execution_machine": "host-a", "repo": "demo", "status": "active", "state": "active",
                       "pr": {"repo": "org/demo", "number": 88, "state": "open", "head_sha": "bbb222"}}],
    }), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--worktrees-fleet", str(head_bump), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-head1", "--json"]) == 0
    pr88 = json.loads(capsys.readouterr().out)["active_prs"][0]
    assert pr88["head_sha"] == "bbb222"
    assert "merge_ready" not in pr88
    assert "review_state" not in pr88

    # Repo-less pr-status payload with `live` block + superseded review -> matches unambiguous PR #88.
    pr_live = tmp_path / "pr_live.json"
    pr_live.write_text(json.dumps([
        {"number": 88, "state": "OPEN", "live": {"verdict": "REQUEST_CHANGES", "checks_state": "failure"}},
    ]), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(pr_live), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-head1", "--json"]) == 0
    pr88_live = json.loads(capsys.readouterr().out)["active_prs"][0]
    assert pr88_live["review_state"] == "changes_requested"
    assert pr88_live["checks_state"] == "failure"

    # Per-reviewer latest disposition: reviewer requests changes then later approves -> approved, not changes_requested.
    pr_re = tmp_path / "pr_re.json"
    pr_re.write_text(json.dumps([
        {
            "repo": "org/demo", "number": 88, "state": "OPEN", "reviewDecision": "",
            "reviews": [
                {"author": {"login": "rev1"}, "state": "CHANGES_REQUESTED"},
                {"author": {"login": "rev1"}, "state": "APPROVED"},
            ],
        }
    ]), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(pr_re), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-head1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["active_prs"][0]["review_state"] == "approved"

    # 9) Advisory mirrored host with projection.quality='current' stays usable; rollup action_required/pending & --pr-status head_sha invalidation.
    mirrored = tmp_path / "mirrored.json"
    mirrored.write_text(json.dumps({
        "hosts": [{
            "machine": "host-mirror", "reachable": True,
            "availability": {"status": "advisory"},
            "projection": {"quality": "current", "observed_at": "2026-12-18T12:00:00Z"},
            "worktrees": [{"id": "host-mirror-wt-m111", "execution_machine": "host-mirror", "repo": "demo", "status": "active", "state": "idle"}],
        }]
    }), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--worktrees-fleet", str(mirrored), "--json"]) == 0
    m_res = json.loads(capsys.readouterr().out)
    assert "host-mirror-wt-m111" in m_res["inserted"]
    assert m_res["sources"][0]["usable"] is True

    # Set merge_ready=True on PR #88 @ bbb222, then feed pending checks -> invalidates merge_ready; action_required -> failure; new head_sha -> clears old review_state.
    pr_ready = tmp_path / "pr_ready.json"
    pr_ready.write_text(json.dumps([{"repo": "org/demo", "number": 88, "state": "OPEN", "head_sha": "bbb222", "merge_ready": True}]), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(pr_ready), "--json"]) == 0
    capsys.readouterr()

    pr_pending = tmp_path / "pr_pending.json"
    pr_pending.write_text(json.dumps([{"repo": "org/demo", "number": 88, "state": "OPEN", "head_sha": "bbb222", "statusCheckRollup": [{"name": "ci", "status": "IN_PROGRESS"}]}]), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(pr_pending), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-head1", "--json"]) == 0
    p88_pend = json.loads(capsys.readouterr().out)["active_prs"][0]
    assert p88_pend["checks_state"] == "pending"
    assert p88_pend["merge_ready"] is False

    pr_actreq = tmp_path / "pr_actreq.json"
    pr_actreq.write_text(json.dumps([{"repo": "org/demo", "number": 88, "state": "OPEN", "headRefOid": "ccc333", "statusCheckRollup": [{"name": "ci", "conclusion": "ACTION_REQUIRED"}]}]), encoding="utf-8")
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(pr_actreq), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-head1", "--json"]) == 0
    p88_new = json.loads(capsys.readouterr().out)["active_prs"][0]
    assert p88_new["head_sha"] == "ccc333"
    assert p88_new["checks_state"] == "failure"
    assert "review_state" not in p88_new

    # 10) BOM-prefixed sync file + `pr-status --all --json` top-level `live` overlay + unavailable --worktree-dir + superseded hold stays open.
    bom_pr = tmp_path / "bom_pr.json"
    bom_pr.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({
            "repo": "org/demo", "pr": 88, "state": "open", "head_sha": "ccc333",
            "prs": [{"repo": "org/demo", "number": 88, "state": "open"}],
            "live": {"verdict": "REQUEST_CHANGES", "checks_state": "failure"},
        }).encode("utf-8")
    )
    assert cli.main(["--db", str(db), "sync", "--pr-status", str(bom_pr), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "get", "host-a-wt-head1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["active_prs"][0]["review_state"] == "changes_requested"

    assert cli.main(["--db", str(db), "guidance", "record", "--worktree-head", "abc", "--behind", "0", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "guidance", "check", "--worktree-dir", str(tmp_path / "not-a-repo"), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["fresh"] is False

    assert cli.main([
        "--db", str(db), "grant", "add", "hold-sup", "--target", "fleet", "--kind", "hold",
        "--verbatim", "old hold", "--origin", "op", "--status", "superseded", "--json",
    ]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "worktree", "cycle-out", "host-a-wt-head1", "--dep", "operator:hold-sup", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "dep", "solve", "--apply", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["auto_satisfied"] == []

