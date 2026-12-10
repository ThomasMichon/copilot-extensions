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


def test_claims_plan_accepts_outbound_inbound_claims_show_shape() -> None:
    payload = {
        "worktree_id": "parent-1234",
        "outbound": [
            {"kind": "pr", "ref": "org/repo#10", "state": "active", "pr_state": "merged"},
            {"kind": "pr", "ref": "org/repo#11", "state": "active", "pr_state": "open"},
            {"kind": "worktree", "ref": "host/repo/child-9999", "state": "at-rest"},
            {"kind": "worktree", "ref": "host/repo/live-8888", "state": "active"},
        ],
        "inbound": [
            {"kind": "worktree", "ref": "host/repo/owner-0001", "state": "active"},
        ],
    }
    plan = reports.classify_claims(payload, known_finalized={"9999"})
    assert plan["counts"]["total"] == 4
    assert plan["counts"]["inbound"] == 1
    assert plan["counts"]["safe_to_sweep"] == 2
    assert plan["counts"]["needs_verification"] == 1
    assert plan["counts"]["keep_live"] == 1
    safe_refs = {item["ref"] for item in plan["safe_to_sweep"]}
    assert safe_refs == {"org/repo#10", "host/repo/child-9999"}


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
    assert sweep["healthy_streak"] == 1
    assert sweep["coverage_gaps_count"] == 0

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
