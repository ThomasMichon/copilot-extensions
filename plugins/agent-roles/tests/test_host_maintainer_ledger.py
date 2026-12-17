"""Unit tests for the cross-worktree host maintainer SQLite ledger CLI and store."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = PLUGIN_ROOT / "skills" / "maintain-agent-infrastructure"
SCRIPTS_DIR = SKILL_DIR / "scripts"
BASE_CHECKLIST = SKILL_DIR / "assets" / "checklist-base.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import host_maintainer_ledger as cli  # type: ignore[import-not-found]  # noqa: E402
import host_maintainer_reports as reports  # type: ignore[import-not-found]  # noqa: E402
import host_maintainer_schema as schema  # type: ignore[import-not-found]  # noqa: E402
import host_maintainer_store as store  # type: ignore[import-not-found]  # noqa: E402


def test_base_checklist_json_loads_and_syncs_with_overlays(tmp_path: Path) -> None:
    base_data = json.loads(BASE_CHECKLIST.read_text(encoding="utf-8"))
    assert base_data["schema_version"] == 1
    assert base_data["layer"] == "base"
    base_ids = {c["check_id"] for c in base_data["checks"]}
    for required in (
        "ssh_mesh_two_way",
        "update_driver_health",
        "harness_full_update",
        "footprint_split_brain",
        "legacy_artifacts_detect",
        "legacy_artifacts_cleanup",
        "session_sync_logs_fresh",
        "final_worktree_bulk_cleanup",
    ):
        assert required in base_ids
    final_cleanup = next(c for c in base_data["checks"] if c["check_id"] == "final_worktree_bulk_cleanup")
    assert final_cleanup["plugin_gate"] == "agent-worktrees"
    assert final_cleanup["mode"] == "grant-gated"
    assert final_cleanup["tier"] == 3
    assert final_cleanup["base_interval_s"] == 43200
    assert final_cleanup["max_interval_s"] == 43200

    harness_overlay = {
        "checks": [
            {
                "check_id": "cde_connections",
                "name": "Declared CDE connections",
                "plugin_gate": "agent-cde",
                "os_gate": "all",
                "mode": "read-only",
                "tier": 3,
                "base_interval_s": 14400,
                "min_interval_s": 1800,
                "max_interval_s": 86400,
            },
            {
                "check_id": "ssh_mesh_two_way",
                "base_interval_s": 1200,
                "min_interval_s": 900,
                "max_interval_s": 3600,
            },
        ]
    }
    knowledge_overlay = {
        "checks": [
            {
                "check_id": "gateway_container_pods",
                "name": "Container pods reachable",
                "plugin_gate": "agent-containers",
                "os_gate": "linux",
                "mode": "read-only",
                "tier": 3,
                "base_interval_s": 14400,
                "min_interval_s": 1800,
                "max_interval_s": 43200,
            },
            {
                "check_id": "storage_device_health",
                "not_applicable": True,
                "not_applicable_reason": "virtualized guest without SMART telemetry",
            },
        ]
    }

    db = tmp_path / "host-a.sqlite3"
    conn = schema.open_ledger(db)
    try:
        res = store.sync_checks(
            conn,
            [("knowledge", knowledge_overlay), ("base", base_data), ("harness", harness_overlay)],
        )
        assert res["layers"] == ["base", "harness", "knowledge"]
        assert res["created"] == len(base_ids) + 2

        win_checks = store.list_checks(
            conn,
            current_os="windows",
            enabled_plugins={"agent-ssh", "agent-worktrees", "agent-cde"},
        )
        win_ids = {c["check_id"] for c in win_checks}
        assert "ssh_mesh_two_way" in win_ids
        assert "cde_connections" in win_ids
        assert "gateway_container_pods" not in win_ids  # linux-only os_gate
        assert "agent_index_health" not in win_ids  # agent-index not enabled
        assert "storage_device_health" not in win_ids  # marked not_applicable

        ssh_row = next(c for c in win_checks if c["check_id"] == "ssh_mesh_two_way")
        assert ssh_row["base_interval_s"] == 1200
        assert ssh_row["layer"] == "base"

        # Disabling without a reason fails loudly.
        with pytest.raises(schema.LedgerError):
            store.sync_checks(
                conn,
                [
                    ("base", base_data),
                    ("knowledge", {"checks": [{"check_id": "disk_space_headroom", "not_applicable": True}]}),
                ],
            )
    finally:
        conn.close()


def test_reliability_adaptive_math_anti_flap_and_flaky_cap(tmp_path: Path) -> None:
    db = tmp_path / "adaptive.sqlite3"
    conn = schema.open_ledger(db)
    try:
        store.sync_checks(
            conn,
            [
                (
                    "base",
                    [
                        {
                            "check_id": "svc_smoke",
                            "name": "Service smoke",
                            "tier": 2,
                            "base_interval_s": 3600,
                            "min_interval_s": 900,
                            "max_interval_s": 14400,
                        }
                    ],
                )
            ],
        )

        # Fail requires --symptom-key (no pre-existing dismissal).
        with pytest.raises(schema.LedgerError):
            store.record_check_run(conn, check_id="svc_smoke", status="fail")

        # First failure tightens interval 3600 -> 1800, sets 2-pass anti-flap hold, opens action item.
        r1 = store.record_check_run(
            conn,
            check_id="svc_smoke",
            status="fail",
            symptom_key="port-timeout",
            severity="high",
            summary="banner timeout",
            run_at="2026-01-01T00:00:00Z",
        )
        assert r1["check"]["current_interval_s"] == 1800
        assert r1["check"]["recovery_hold_remaining"] == 2
        assert r1["action_item"] is not None
        action_id = r1["action_item"]["id"]
        assert r1["action_item"]["commission_status"] == "unassigned"

        # Second failure on same symptom deduplicates to the same action item and hits min_interval_s.
        r2 = store.record_check_run(
            conn,
            check_id="svc_smoke",
            status="fail",
            symptom_key="port-timeout",
            run_at="2026-01-01T00:30:00Z",
        )
        assert r2["action_item"]["id"] == action_id
        assert r2["check"]["current_interval_s"] == 900
        assert r2["check"]["consecutive_failures"] == 2

        # Cannot resolve action item before a verified pass after last_seen_at.
        with pytest.raises(schema.LedgerError):
            store.close_action_item(conn, action_id, disposition="resolved")

        # Assign fix driver -> commission_status advances to 'assigned' and unassigned filter drops it.
        updated = store.update_action_item(conn, action_id, assigned_agent="worker-1234")
        assert updated["commission_status"] == "assigned"
        assert store.list_action_items(conn, status="open", unassigned_only=True) == []

        # First 2 passes stay at min_interval_s (anti-flap hold).
        p1 = store.record_check_run(conn, check_id="svc_smoke", status="pass", run_at="2026-01-01T01:00:00Z")
        assert p1["check"]["current_interval_s"] == 900
        assert p1["check"]["recovery_hold_remaining"] == 1

        p2 = store.record_check_run(conn, check_id="svc_smoke", status="pass", run_at="2026-01-01T01:15:00Z")
        assert p2["check"]["current_interval_s"] == 900
        assert p2["check"]["recovery_hold_remaining"] == 0

        # Resolve action item now that pass is recorded at >= last_seen_at.
        closed = store.close_action_item(conn, action_id, disposition="resolved")
        assert closed["status"] == "resolved"
        assert closed["commission_status"] == "fixed"

        # 3rd pass grows interval x1.5 (900 -> 1350), capped at base (3600) while rolling rate > 0.15.
        p3 = store.record_check_run(conn, check_id="svc_smoke", status="pass", run_at="2026-01-01T01:30:00Z")
        assert p3["check"]["current_interval_s"] == 1350
        assert p3["check"]["rolling_failure_rate"] == 0.4  # 2 fails / 5 runs

        # Drive rolling rate down below 0.15 (need 20-run window with <= 2 fails -> 14 total runs = 2/14 = 0.1429).
        interval = p3["check"]["current_interval_s"]
        for i in range(4, 15):
            pr = store.record_check_run(
                conn,
                check_id="svc_smoke",
                status="pass",
                run_at=f"2026-01-01T{i:02d}:00:00Z",
            )
            interval = pr["check"]["current_interval_s"]
            if pr["check"]["rolling_failure_rate"] > 0.15:
                assert interval <= 3600
        # Once rolling failure rate <= 0.15, backoff can exceed base_interval_s toward max_interval_s.
        p_final = store.record_check_run(
            conn, check_id="svc_smoke", status="pass", run_at="2026-01-01T16:00:00Z"
        )
        assert p_final["check"]["rolling_failure_rate"] <= 0.15
        assert p_final["check"]["current_interval_s"] > 3600

        # Unknown status holds at base_interval_s without clearing streak.
        u1 = store.record_check_run(
            conn, check_id="svc_smoke", status="unknown", run_at="2026-01-01T20:00:00Z"
        )
        assert u1["check"]["current_interval_s"] == 3600
    finally:
        conn.close()


def test_cli_renders_byte_capped_views_and_export_import_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db1 = tmp_path / "one.sqlite3"
    cp_out = tmp_path / "checkpoint.md"
    sum_out = tmp_path / "rolling-summary.md"
    led_out = tmp_path / "ledger.md"
    exp_out = tmp_path / "export.json"

    assert cli.main(["--db", str(db1), "--host", "host-alpha", "init", "--json"]) == 0
    assert (
        cli.main(
            [
                "--db",
                str(db1),
                "--host",
                "host-alpha",
                "charter",
                "set",
                "--owner-worktree-id",
                "host-alpha-wt-1234",
                "--layers",
                "base,harness,knowledge",
                "--wake-handle",
                "schedule#3",
                "--json",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--db",
                str(db1),
                "grant",
                "add",
                "g-update",
                "--target",
                "host-alpha",
                "--kind",
                "grant",
                "--verbatim",
                "Allow routine repository updates through normal owners",
                "--origin",
                "operator-directive-1",
                "--json",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--db",
                str(db1),
                "checks",
                "sync",
                "--layer",
                f"base:@{BASE_CHECKLIST}",
                "--json",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--db",
                str(db1),
                "checks",
                "record",
                "update_driver_health",
                "--status",
                "fail",
                "--symptom-key",
                "supervisor-timeout",
                "--severity",
                "high",
                "--issue-url",
                "https://github.com/example/repo/issues/99",
                "--summary",
                "readiness timeout",
                "--json",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--db",
                str(db1),
                "--host",
                "host-alpha",
                "sweep",
                "record",
                "--checks-due",
                "2",
                "--checks-run",
                "2",
                "--checks-passed",
                "1",
                "--checks-failed",
                "1",
                "--summary",
                "1 update-driver failure tracked",
                "--json",
            ]
        )
        == 0
    )

    assert cli.main(["--db", str(db1), "render", "checkpoint", "--max-bytes", "1024", "--out", str(cp_out)]) == 0
    assert cli.main(["--db", str(db1), "render", "summary", "--max-bytes", "4096", "--out", str(sum_out)]) == 0
    assert cli.main(["--db", str(db1), "render", "ledger", "--max-bytes", "4096", "--out", str(led_out)]) == 0

    cp_text = cp_out.read_text(encoding="utf-8")
    sum_text = sum_out.read_text(encoding="utf-8")
    led_text = led_out.read_text(encoding="utf-8")
    assert len(cp_text.encode("utf-8")) <= 1024
    assert len(sum_text.encode("utf-8")) <= 4096
    assert len(led_text.encode("utf-8")) <= 4096
    assert "unassigned=1" in cp_text
    assert "UNASSIGNED" in sum_text
    assert "update_driver_health" in led_text

    # Export and re-import into a second SQLite DB (simulating cross-worktree/machine transfer).
    capsys.readouterr()
    assert cli.main(["--db", str(db1), "export", "--out", str(exp_out)]) == 0
    db2 = tmp_path / "two.sqlite3"
    assert cli.main(["--db", str(db2), "import", f"@{exp_out}", "--json"]) == 0

    conn2 = schema.open_ledger(db2)
    try:
        charter2 = store.get_charter(conn2, host="host-alpha")
        assert charter2 is not None
        assert charter2["owner_worktree_id"] == "host-alpha-wt-1234"
        actions2 = store.list_action_items(conn2, status="open", unassigned_only=True)
        assert len(actions2) == 1
        assert actions2[0]["symptom_key"] == "supervisor-timeout"
        assert actions2[0]["issue_url"] == "https://github.com/example/repo/issues/99"
        assert reports.export_ledger(conn2)["sweeps"][0]["healthy_streak"] == 0
    finally:
        conn2.close()


def test_review_regressions_atomicity_clamping_streak_and_import_guard(tmp_path: Path) -> None:
    # Tuple expected_type error formatting (no AttributeError on --layer base:null).
    with pytest.raises(schema.LedgerError, match="dict or list"):
        schema.parse_json_arg("--layer(base)", "null", (dict, list))

    db = tmp_path / "regressions.sqlite3"
    conn = schema.open_ledger(db)
    try:
        # enabled: false without not_applicable_reason must fail for new check and overlay.
        with pytest.raises(schema.LedgerError, match="not_applicable_reason"):
            store.sync_checks(
                conn,
                [
                    (
                        "base",
                        [
                            {
                                "check_id": "chk_a",
                                "name": "Check A",
                                "base_interval_s": 3600,
                                "min_interval_s": 900,
                                "max_interval_s": 43200,
                                "enabled": False,
                            }
                        ],
                    )
                ],
            )

        store.sync_checks(
            conn,
            [
                (
                    "base",
                    [
                        {
                            "check_id": "chk_a",
                            "name": "Check A",
                            "base_interval_s": 43200,
                            "min_interval_s": 900,
                            "max_interval_s": 43200,
                        }
                    ],
                )
            ],
        )
        with pytest.raises(schema.LedgerError, match="not_applicable_reason"):
            store.sync_checks(
                conn,
                [
                    ("base", [{"check_id": "chk_a", "name": "Check A", "base_interval_s": 43200, "min_interval_s": 900, "max_interval_s": 43200}]),
                    ("knowledge", [{"check_id": "chk_a", "enabled": False}]),
                ],
            )

        # Clamping current_interval_s recomputes next_due_at from last_run_at.
        store.record_check_run(conn, check_id="chk_a", status="pass", run_at="2026-01-01T00:00:00Z")
        before = store.list_checks(conn)[0]
        assert before["next_due_at"] == "2026-01-01T12:00:00+00:00"
        store.sync_checks(
            conn,
            [
                ("base", [{"check_id": "chk_a", "name": "Check A", "base_interval_s": 3600, "min_interval_s": 900, "max_interval_s": 3600}]),
            ],
        )
        after = store.list_checks(conn)[0]
        assert after["current_interval_s"] == 3600
        assert after["next_due_at"] == "2026-01-01T01:00:00+00:00"

        # Failed run insert (invalid sweep_id FK) rolls back the opened action_item atomically.
        with pytest.raises(schema.LedgerError):
            store.record_check_run(
                conn,
                check_id="chk_a",
                status="fail",
                symptom_key="fk-rollback-test",
                sweep_id=99999,
            )
        assert store.list_action_items(conn, status="all") == []

        # Partial sweep (due=5, run=0) must NOT advance healthy_streak.
        sw_partial = store.record_sweep(
            conn,
            host="host-a",
            checks_due=5,
            checks_run=0,
            checks_passed=0,
            checks_failed=0,
        )
        assert sw_partial["healthy_streak"] == 0
        sw_full = store.record_sweep(
            conn,
            host="host-a",
            checks_due=5,
            checks_run=5,
            checks_passed=5,
            checks_failed=0,
        )
        assert sw_full["healthy_streak"] == 1

        # Importing into a nonempty database refuses without modifying existing data.
        exported = reports.export_ledger(conn)
        with pytest.raises(schema.LedgerError, match="nonempty"):
            reports.import_ledger(conn, exported)
        assert len(store.list_checks(conn)) == 1

        # Out-of-order / stale check runs must not rewind failure state or allow premature close.
        f12 = store.record_check_run(
            conn,
            check_id="chk_a",
            status="fail",
            symptom_key="late-arrival-symptom",
            run_at="2026-01-02T12:00:00Z",
        )
        aid = f12["action_item"]["id"]
        with pytest.raises(schema.LedgerError, match="stale"):
            store.record_check_run(
                conn,
                check_id="chk_a",
                status="fail",
                symptom_key="late-arrival-symptom",
                run_at="2026-01-02T10:00:00Z",
            )
        # Even standalone action open with an earlier timestamp preserves monotonic last_seen_at.
        a_old = store.open_or_update_action_item(
            conn,
            check_id="chk_a",
            symptom_key="late-arrival-symptom",
            seen_at="2026-01-02T10:00:00Z",
        )
        assert a_old["last_seen_at"] == "2026-01-02T12:00:00+00:00"
        with pytest.raises(schema.LedgerError, match="stale"):
            store.record_check_run(
                conn,
                check_id="chk_a",
                status="pass",
                run_at="2026-01-02T11:00:00Z",
            )
        with pytest.raises(schema.LedgerError, match="verified 'pass'"):
            store.close_action_item(conn, aid, disposition="resolved")
    finally:
        conn.close()
