"""Tests for bulk joint cleanup (`cleanup --clean --paired` and repeatable `--worktree-id --paired`) (#16130)."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import cleanup_gc_cli, paired_cleanup, tracking


def _parse_cleanup(*argv: str) -> Any:
    return m.build_parser().parse_args(["cleanup", *argv])


def _seed_record(
    tdir: Path,
    wid: str,
    *,
    started_at: str = "2026-09-01T10:00:00",
    pair_role: str | None = "harness",
    pair_kind: str | None = "worktree",
    status: str = "finalized",
    kind: str = "session",
) -> tracking.WorktreeRecord:
    rec = tracking.WorktreeRecord(
        worktree_id=wid,
        branch=f"worktree/{wid}",
        worktree_path=str(tdir / wid),
        repo="harness-repo",
        machine="test-host",
        platform="wsl",
        started_at=started_at,
        last_resumed_at=started_at,
        resume_count=0,
        title=None,
        status=status,  # type: ignore[arg-type]
        completed_at=started_at if status == "finalized" else None,
        kind=kind,  # type: ignore[arg-type]
        pair_id=f"pair-{wid}" if pair_role else None,
        pair_role=pair_role,
        pair_kind=pair_kind,
        pair_ref=f"test-host/knowledge-repo/{wid}-k" if pair_role else None,
    )
    tracking.save_record(rec, tdir / f"{wid}.yaml")
    return rec


def test_cleanup_clean_paired_json_removes_eligible_and_skips_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    _seed_record(tdir, "wt-old", started_at="2026-08-01T10:00:00")
    _seed_record(tdir, "wt-blocked", started_at="2026-08-02T10:00:00", status="active")
    _seed_record(tdir, "wt-retired", started_at="2026-08-03T10:00:00")
    _seed_record(tdir, "wt-unpaired", pair_role=None, pair_kind=None)
    _seed_record(tdir, "wt-companion", pair_role="knowledge")
    _seed_record(tdir, "wt-archived", status="archived")
    _seed_record(tdir, "wt-managed", kind="bridge")
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tdir)

    seen: list[str] = []

    def _fake_reap_pair(wid: str, **kwargs: Any) -> dict[str, Any]:
        seen.append(wid)
        if wid == "wt-old":
            return {"ok": True, "removed": True, "already_retired": False, "reason": "", "warnings": []}
        if wid == "wt-blocked":
            return {
                "ok": False, "removed": False, "already_retired": False,
                "reason": "harness member not finalized", "warnings": ["active worktree"],
            }
        if wid == "wt-retired":
            return {
                "ok": True, "removed": False, "already_retired": True,
                "reason": "pair already retired; completed history retained", "warnings": [],
            }
        raise AssertionError(f"unexpected candidate: {wid}")

    monkeypatch.setattr(paired_cleanup, "reap_pair", _fake_reap_pair)

    rc = cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired", "--json"))
    assert rc == 0
    assert seen == ["wt-old", "wt-blocked", "wt-retired"]
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "bulk-paired"
    assert payload["removed_count"] == 1
    assert payload["already_retired_count"] == 1
    assert payload["skipped_count"] == 1
    assert payload["removed"][0]["worktree_id"] == "wt-old"
    assert payload["already_retired"][0]["worktree_id"] == "wt-retired"
    assert payload["skipped"] == [{
        "worktree_id": "wt-blocked",
        "reason": "harness member not finalized",
        "warnings": ["active worktree"],
    }]


def test_cleanup_repeatable_worktree_id_with_paired_processes_all_and_dedups(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    seen: list[str] = []

    def _fake_reap_pair(wid: str, **kwargs: Any) -> dict[str, Any]:
        seen.append(wid)
        if wid == "wt-b":
            return {"ok": False, "removed": False, "already_retired": False, "reason": "dirty companion", "warnings": []}
        return {"ok": True, "removed": True, "already_retired": False, "reason": "", "warnings": []}

    monkeypatch.setattr(paired_cleanup, "reap_pair", _fake_reap_pair)

    rc = cleanup_gc_cli.cmd_cleanup(
        _parse_cleanup("--worktree-id", "wt-a", "--worktree-id", "wt-b", "--worktree-id", "wt-a", "--worktree-id", "wt-c", "--paired", "--json")
    )
    # Explicit selection returns 1 when any selected pair is skipped, while still removing the safe ones.
    assert rc == 1
    assert seen == ["wt-a", "wt-b", "wt-c"]
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is False
    assert [r["worktree_id"] for r in payload["removed"]] == ["wt-a", "wt-c"]
    assert [s["worktree_id"] for s in payload["skipped"]] == ["wt-b"]

    # When all explicit selections succeed, exit code is 0.
    seen.clear()
    rc_ok = cleanup_gc_cli.cmd_cleanup(
        _parse_cleanup("--worktree-id", "wt-a", "--worktree-id", "wt-c", "--paired", "--json")
    )
    assert rc_ok == 0
    payload_ok = json.loads(capfd.readouterr().out)
    assert payload_ok["ok"] is True
    assert payload_ok["removed_count"] == 2
    assert payload_ok["skipped_count"] == 0


def test_single_worktree_id_paired_preserves_legacy_single_item_envelope(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    expected = {
        "ok": True, "worktree_id": "wt-single", "removed": True,
        "already_retired": False, "reason": "", "warnings": [],
    }
    monkeypatch.setattr(paired_cleanup, "reap_pair", lambda wid, **kw: expected)

    rc = cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--worktree-id", "wt-single", "--paired", "--json"))
    assert rc == 0
    assert json.loads(capfd.readouterr().out) == {"version": 1, **expected}


@pytest.mark.parametrize("argv", [
    ("--paired",),
    ("--paired", "--clean", "--force"),
    ("--paired", "--clean", "--automatic"),
    ("--paired", "--clean", "--reconcile-prs"),
    ("--paired", "--clean", "--worktree-id", "wt-a"),
    ("--paired", "--worktree-id", "wt-a", "--worktree-id", "wt-b", "--force"),
    ("--worktree-id", "wt-a", "--worktree-id", "wt-b"),
    ("--paired", "--worktree-id", "   "),
])
def test_paired_bulk_flag_refusals_fail_closed_before_reap(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], argv: tuple[str, ...],
) -> None:
    monkeypatch.setattr(
        paired_cleanup, "reap_pair",
        lambda *a, **k: pytest.fail("invalid invocation must never call reap_pair"),
    )
    rc = cleanup_gc_cli.cmd_cleanup(_parse_cleanup(*argv))
    assert rc == 2
    capfd.readouterr()


def test_cleanup_clean_paired_text_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tdir)

    buf_empty = io.StringIO()
    with redirect_stdout(buf_empty):
        assert cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired")) == 0
    assert "No paired worktrees to clean." in buf_empty.getvalue()

    _seed_record(tdir, "wt-1", started_at="2026-08-01T10:00:00")
    _seed_record(tdir, "wt-2", started_at="2026-08-02T10:00:00")
    monkeypatch.setattr(
        paired_cleanup,
        "reap_pair",
        lambda wid, **kw: (
            {"ok": True, "removed": True, "already_retired": False, "reason": "", "warnings": []}
            if wid == "wt-1"
            else {"ok": False, "removed": False, "already_retired": False, "reason": "held claims", "warnings": []}
        ),
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired")) == 0
    out = buf.getvalue()
    assert "removed wt-1: pair removed" in out
    assert "skipped wt-2: held claims" in out
    assert "Paired cleanup: 1 removed, 0 already retired, 1 skipped." in out


def test_cleanup_clean_paired_reports_post_removal_incomplete_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    _seed_record(tdir, "wt-partial", started_at="2026-08-01T10:00:00")
    _seed_record(tdir, "wt-good", started_at="2026-08-02T10:00:00")
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tdir)

    def _fake_reap_pair(wid: str, **kwargs: Any) -> dict[str, Any]:
        if wid == "wt-partial":
            return {
                "ok": False,
                "removed": True,
                "already_retired": False,
                "reason": "joint removal complete; record retirement remains retryable",
                "warnings": ["record retirement retryable"],
            }
        return {"ok": True, "removed": True, "already_retired": False, "reason": "", "warnings": []}

    monkeypatch.setattr(paired_cleanup, "reap_pair", _fake_reap_pair)

    rc = cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired", "--json"))
    assert rc == 1
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is False
    assert payload["removed_count"] == 1
    assert payload["skipped_count"] == 0
    assert payload["failed_count"] == 1
    assert payload["failed"] == [{
        "worktree_id": "wt-partial",
        "removed": True,
        "partial_removal": False,
        "reason": "joint removal complete; record retirement remains retryable",
        "warnings": ["record retirement retryable"],
    }]

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc_text = cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired"))
    assert rc_text == 1
    text = buf.getvalue()
    assert "failed wt-partial (checkouts removed; incomplete)" in text
    assert "1 failed." in text


def test_cleanup_clean_paired_reports_one_half_partial_removal_as_failed_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    _seed_record(tdir, "wt-half", started_at="2026-08-01T10:00:00")
    _seed_record(tdir, "wt-ok", started_at="2026-08-02T10:00:00")
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tdir)

    def _fake_reap_pair(wid: str, **kwargs: Any) -> dict[str, Any]:
        if wid == "wt-half":
            return {
                "ok": False,
                "removed": False,
                "partial_removal": True,
                "already_retired": False,
                "reason": "companion checkout removal failed after harness removal",
                "warnings": ["companion busy"],
            }
        return {"ok": True, "removed": True, "already_retired": False, "reason": "", "warnings": []}

    monkeypatch.setattr(paired_cleanup, "reap_pair", _fake_reap_pair)
    rc = cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired", "--json"))
    assert rc == 1
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is False
    assert [r["worktree_id"] for r in payload["removed"]] == ["wt-ok"]
    assert payload["skipped_count"] == 0
    assert payload["failed"] == [{
        "worktree_id": "wt-half",
        "removed": False,
        "partial_removal": True,
        "reason": "companion checkout removal failed after harness removal",
        "warnings": ["companion busy"],
    }]

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc_text = cleanup_gc_cli.cmd_cleanup(_parse_cleanup("--clean", "--paired"))
    assert rc_text == 1
    assert "failed wt-half (partial checkout removal; incomplete)" in buf.getvalue()
