"""Tests for legacy boolean follow_up provenance in ``agent-worktrees follow-ups`` (#16131)."""

from __future__ import annotations

import argparse
import io
import json
import types
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from agent_worktrees import follow_ups_cli, tracking, tracking_claims, worktree_identity
from agent_worktrees.effort_focus import ActiveEffort


def _seed_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tdir = tmp_path / "worktrees"
    tdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tdir)
    wdir = tmp_path / "wt-legacy"
    wdir.mkdir(exist_ok=True)
    tracking.create_new_record(
        "wt-legacy", "worktree/wt-legacy", str(wdir), "sample-repo",
        "test-host", "wsl", tdir,
    )
    monkeypatch.setattr(
        "agent_worktrees.config.load_config",
        lambda *a, **k: types.SimpleNamespace(machine="test-host"),
    )
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id", lambda wid, cfg_: wid or "wt-legacy")
    return tdir / "wt-legacy.yaml"


def _show_args(*, json_out: bool) -> argparse.Namespace:
    return argparse.Namespace(
        target=[],
        follow_up_refs=None,
        follow_up_result_ref=None,
        follow_up_reason="",
        follow_up_worktree=None,
        json=json_out,
    )


def test_legacy_follow_up_json_includes_provenance_and_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    rec_path = _seed_record(tmp_path, monkeypatch)
    rec = tracking.load_record(rec_path)
    rec.follow_up = True
    rec.started_at = "2026-09-09T09:00:00"
    rec.last_resumed_at = "2026-09-10T11:00:00"
    rec.status_note_at = "2026-09-10T12:00:00"
    rec.activity = "Waiting on review feedback"
    rec.activity_at = "2026-09-10T12:05:00"
    rec.summary = "Pending follow-up verification"
    rec.active_effort = ActiveEffort(
        path="efforts/active/sample/demo/README.md",
        participant="lead",
        slice="Phase 1",
    )
    rec.sessions = [
        tracking.SessionEntry(
            session_id="sess-1",
            started_at="2026-09-09T09:00:00",
            ended_at="2026-09-09T11:30:00",
        ),
        tracking.SessionEntry(
            session_id="sess-2",
            started_at="2026-09-10T11:00:00",
            ended_at="2026-09-10T13:15:00",
        ),
    ]
    tracking.save_record(rec, rec_path)

    assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=True)) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["legacy_follow_up"] is True
    assert payload["open_count"] == 1
    assert payload["follow_ups"] == []
    prov = payload["legacy_provenance"]
    assert prov["status_note_at"] == "2026-09-10T12:00:00"
    assert prov["activity"] == "Waiting on review feedback"
    assert prov["activity_at"] == "2026-09-10T12:05:00"
    assert prov["summary"] == "Pending follow-up verification"
    assert prov["effort_focus"] == {
        "path": "efforts/active/sample/demo/README.md",
        "participant": "lead",
        "slice": "Phase 1",
    }
    assert prov["last_session_at"] == "2026-09-10T13:15:00"
    assert prov["resolution_commands"] == {
        "resolve": "agent-worktrees --project sample-repo follow-ups resolve legacy --worktree wt-legacy --result-ref <ref>",
        "dismiss": 'agent-worktrees --project sample-repo follow-ups dismiss legacy --worktree wt-legacy --reason "<why>"',
    }


def test_legacy_follow_up_text_prints_provenance_and_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec_path = _seed_record(tmp_path, monkeypatch)
    rec = tracking.load_record(rec_path)
    rec.follow_up = True
    rec.status_note_at = "2026-09-10T12:00:00"
    rec.activity = "Verify post-merge status"
    rec.summary = "Legacy flag note"
    rec.active_effort = ActiveEffort(
        path="efforts/active/sample/demo/README.md",
        participant="lead",
        slice="Phase 2",
    )
    tracking.save_record(rec, rec_path)

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=False)) == 0
    out = buf.getvalue()
    assert "legacy boolean follow_up=true" in out
    assert "status_note_at: 2026-09-10T12:00:00" in out
    assert "activity: Verify post-merge status" in out
    assert "summary: Legacy flag note" in out
    assert "effort_focus: efforts/active/sample/demo/README.md :: Phase 2" in out
    assert "agent-worktrees --project sample-repo follow-ups resolve legacy --worktree wt-legacy --result-ref <ref>" in out
    assert 'agent-worktrees --project sample-repo follow-ups dismiss legacy --worktree wt-legacy --reason "<why>"' in out


def test_legacy_provenance_omitted_when_no_legacy_flag_or_when_itemized_entries_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    rec_path = _seed_record(tmp_path, monkeypatch)
    # No legacy flag -> omitted.
    assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=True)) == 0
    plain = json.loads(capfd.readouterr().out)
    assert "legacy_provenance" not in plain

    # Both legacy flag AND itemized entries -> omitted (itemized list is authoritative).
    rec = tracking.load_record(rec_path)
    rec.follow_up = True
    rec.follow_ups = [tracking_claims.FollowUpRecord(id="fu-1", summary="explicit item")]
    tracking.save_record(rec, rec_path)
    assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=True)) == 0
    itemized = json.loads(capfd.readouterr().out)
    assert "legacy_provenance" not in itemized


def test_legacy_provenance_uses_newest_activation_or_resume_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees.tracking_session_activations import SessionActivation

    rec_path = _seed_record(tmp_path, monkeypatch)
    rec = tracking.load_record(rec_path)
    rec.follow_up = True
    rec.started_at = "2026-09-01T08:00:00"
    rec.last_resumed_at = "2026-09-12T10:00:00"
    rec.sessions = [
        tracking.SessionEntry(
            session_id="sess-resumed",
            started_at="2026-09-01T08:00:00",
            activations=[
                SessionActivation(
                    ordinal=1,
                    started_at="2026-09-01T08:00:00",
                    start_recorded_at="2026-09-01T08:00:00",
                    ended_at="2026-09-01T09:00:00",
                ),
                SessionActivation(
                    ordinal=2,
                    started_at="2026-09-14T16:30:00",
                    start_recorded_at="2026-09-14T16:30:00",
                ),
            ],
        ),
    ]
    tracking.save_record(rec, rec_path)
    assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=True)) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["legacy_provenance"]["last_session_at"] == "2026-09-14T16:30:00"

    # When last_resumed_at is newer than recorded session intervals, it wins.
    rec.last_resumed_at = "2026-09-15T11:45:00"
    tracking.save_record(rec, rec_path)
    assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=True)) == 0
    payload2 = json.loads(capfd.readouterr().out)
    assert payload2["legacy_provenance"]["last_session_at"] == "2026-09-15T11:45:00"


def test_legacy_provenance_compares_offsets_chronologically_and_includes_selected_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import config as cfg

    rec_path = _seed_record(tmp_path, monkeypatch)
    rec = tracking.load_record(rec_path)
    rec.follow_up = True
    # 10:00+02:00 is 08:00Z, whereas 09:00+00:00 is 09:00Z (1 hour newer).
    rec.started_at = "2026-09-10T10:00:00+02:00"
    rec.last_resumed_at = "2026-09-10T10:00:00+02:00"
    rec.sessions = [
        tracking.SessionEntry(
            session_id="sess-tz",
            started_at="2026-09-10T10:00:00+02:00",
            ended_at="2026-09-10T09:00:00+00:00",
        ),
    ]
    tracking.save_record(rec, rec_path)
    monkeypatch.setattr(cfg, "active_project", lambda: "alpha")

    assert follow_ups_cli.cmd_follow_ups(_show_args(json_out=True)) == 0
    payload = json.loads(capfd.readouterr().out)
    prov = payload["legacy_provenance"]
    assert prov["last_session_at"] == "2026-09-10T09:00:00+00:00"
    assert prov["resolution_commands"] == {
        "resolve": "agent-worktrees --project alpha follow-ups resolve legacy --worktree wt-legacy --result-ref <ref>",
        "dismiss": 'agent-worktrees --project alpha follow-ups dismiss legacy --worktree wt-legacy --reason "<why>"',
    }
