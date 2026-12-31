"""Admission-only constraints survive the finite Windows admission callback."""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

from agent_worktrees import config as cfg, launch_seed_native as native, launch_seed_state as seeds
from agent_worktrees import launch_execution, launch_seed_exec, locks, session_liveness, sessions, tracking
from test_launch_seed_native import record as record


def test_exact_resume_setup_keeps_legacy_incarnation_unknown(
    record: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = tracking.load_record(record)
    current.kind = "session"
    current.status = "complete"
    current.head_session = "native-original"
    current.sessions = [tracking.SessionEntry("native-original", current.started_at)]
    tracking.save_record(current, record)
    lines = record.read_text(encoding="utf-8").splitlines(keepends=True)
    record.write_text(
        "".join(line for line in lines if not line.startswith("creation_nonce:")), encoding="utf-8",
    )
    assert not tracking.load_record(record).creation_nonce
    monkeypatch.setattr(sessions, "has_mux_session", lambda _id: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _id: "dead")
    correlation = launch_execution.Correlation("a" * 32, "b" * 32)
    launch_seed_exec.retain_resolution_planned_status(
        record, correlation.attempt_id, correlation.resolution_id, "complete",
    )

    setup = native.prepare(
        record, ["pwsh", "-File", "default-setup.ps1"], seed_id=None,
        setup=True, pid=os.getpid(), process_start_time=locks.process_start_time(os.getpid()),
        correlation=correlation, admission_only=True, native_resume_session="native-original",
    )
    saved = launch_execution.read(record.parent, correlation.attempt_id, setup["operation_id"])
    assert saved["creation_nonce"] is None
    assert [event["phase"] for event in saved["events"]] == ["execution-requested", "process-spawned"]
    assert saved["events"][-1]["details"]["boundary"] == "launcher-command"
    assert not tracking.load_record(record).creation_nonce

    child = launch_execution.Correlation(
        correlation.attempt_id, correlation.resolution_id, setup["operation_id"],
    )
    backend = native.prepare(
        record, ["copilot", "--acp", "--stdio"], seed_id=None,
        correlation=child, admission_only=True, native_resume_session="native-original",
    )
    native.admit(
        record, child, backend["operation_id"],
        admission_only=True, native_resume_session="native-original",
    )
    native.interrupted(record, child, backend["operation_id"])
    with pytest.raises(ValueError, match="do not replay"):
        native.admit(
            record, child, backend["operation_id"],
            admission_only=True, native_resume_session="native-original",
        )


@pytest.mark.parametrize("change", ["none", "seed", "resume-live"])
def test_admit_cli_rechecks_preserved_seed_and_native_resume(
    record: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str,
) -> None:
    seed = seeds.stage(record, kind="new", text="preserved")
    assert seed is not None
    monkeypatch.setattr(sessions, "has_mux_session", lambda *_: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "dead")
    current = tracking.load_record(record)
    current.head_session = "native-original"
    current.sessions = [tracking.SessionEntry("native-original", current.started_at)]
    tracking.save_record(current, record)
    prepared = native.prepare(
        record, ["copilot", "--resume=native-original"], seed_id=None,
        admission_only=True, preserve_seed_id=seed.seed_id,
        native_resume_session="native-original",
    )
    if change == "seed":
        seeds.stage(record, kind="new", text="replacement")
    elif change == "resume-live":
        monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "alive")
    before = seeds.peek(record)
    assert before is not None
    monkeypatch.setattr(native, "require_current_runtime", lambda root: None)
    monkeypatch.setattr(sys, "argv", [
        "launch_seed_native", "--contract-version", "1", "--root", str(cfg.install_dir()),
        "--record", str(record), "--phase", "admit",
        "--launch-attempt-id", prepared["attempt_id"],
        "--launch-resolution-id", prepared["resolution_id"],
        "--operation-id", prepared["operation_id"], "--admission-only",
        "--preserve-seed-id", seed.seed_id, "--native-resume-session", "native-original",
    ])
    assert native.main() == (0 if change == "none" else 3)
    output = capsys.readouterr()
    assert ('"recorded": true' in output.out) is (change == "none")
    assert ("Startup admission refused: ValueError: " in output.err) is (change != "none")
    assert seeds.peek(record) == before
    assert before.handoff_id is None


@pytest.mark.parametrize("status", ["complete", "completed", "finalized"])
def test_admit_cli_allows_retained_completed_session_worktree_with_preserved_seed(
    record: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    status: tracking.WorktreeStatus,
) -> None:
    seed = seeds.stage(record, kind="new", text="preserved")
    assert seed is not None
    monkeypatch.setattr(sessions, "has_mux_session", lambda *_: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "dead")
    current = tracking.load_record(record)
    current.kind = "session"
    current.status = status
    current.head_session = "native-original"
    current.sessions = [tracking.SessionEntry("native-original", current.started_at)]
    tracking.save_record(current, record)
    prepared = native.prepare(
        record, ["copilot", "--acp", "--stdio"], seed_id=None,
        admission_only=True, preserve_seed_id=seed.seed_id,
        native_resume_session="native-original",
    )
    monkeypatch.setattr(native, "require_current_runtime", lambda root: None)
    monkeypatch.setattr(sys, "argv", [
        "launch_seed_native", "--contract-version", "1", "--root", str(cfg.install_dir()),
        "--record", str(record), "--phase", "admit",
        "--launch-attempt-id", prepared["attempt_id"],
        "--launch-resolution-id", prepared["resolution_id"],
        "--operation-id", prepared["operation_id"], "--admission-only",
        "--preserve-seed-id", seed.seed_id, "--native-resume-session", "native-original",
    ])
    assert native.main() == 0
    assert '"recorded": true' in capsys.readouterr().out
    assert seeds.peek(record) == seed


@pytest.mark.parametrize("before_status,after_status,kind", [
    ("active", "complete", "session"),
    ("active", "finalized", "session"),
    ("complete", "finalized", "session"),
    ("complete", "finalizing", "session"),
])
def test_admit_cli_refuses_mid_launch_terminal_transition_under_native_resume(
    record: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    before_status: tracking.WorktreeStatus, after_status: tracking.WorktreeStatus,
    kind: tracking.WorktreeKind,
) -> None:
    monkeypatch.setattr(sessions, "has_mux_session", lambda *_: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "dead")
    current = tracking.load_record(record)
    current.kind = kind
    current.status = before_status
    current.head_session = "native-original"
    current.sessions = [tracking.SessionEntry("native-original", current.started_at)]
    tracking.save_record(current, record)
    prepared = native.prepare(
        record, ["copilot", "--acp", "--stdio"], seed_id=None,
        admission_only=True, native_resume_session="native-original",
    )
    updated = tracking.load_record(record)
    updated.status = after_status
    tracking.save_record(updated, record)
    monkeypatch.setattr(native, "require_current_runtime", lambda root: None)
    monkeypatch.setattr(sys, "argv", [
        "launch_seed_native", "--contract-version", "1", "--root", str(cfg.install_dir()),
        "--record", str(record), "--phase", "admit",
        "--launch-attempt-id", prepared["attempt_id"],
        "--launch-resolution-id", prepared["resolution_id"],
        "--operation-id", prepared["operation_id"], "--admission-only",
        "--native-resume-session", "native-original",
    ])
    assert native.main() == 3
    assert "Startup admission refused: ValueError: " in capsys.readouterr().err


@pytest.mark.parametrize("kind,status", [
    ("bridge", "complete"),
    ("system", "finalized"),
    ("session", "finalizing"),
    ("session", "archived"),
])
def test_prepare_refuses_managed_terminal_or_non_resumable_status_under_native_resume(
    record: Path, monkeypatch: pytest.MonkeyPatch, kind: tracking.WorktreeKind,
    status: tracking.WorktreeStatus,
) -> None:
    monkeypatch.setattr(sessions, "has_mux_session", lambda *_: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "dead")
    current = tracking.load_record(record)
    current.kind = kind
    current.status = status
    current.head_session = "native-original"
    current.sessions = [tracking.SessionEntry("native-original", current.started_at)]
    tracking.save_record(current, record)
    with pytest.raises(ValueError, match="refused"):
        native.prepare(
            record, ["copilot", "--acp", "--stdio"], seed_id=None,
            admission_only=True, native_resume_session="native-original",
        )


@pytest.mark.parametrize("corruption", ["missing", "invalid_json", "wrong_schema"])
def test_correlated_native_prepare_refuses_missing_or_malformed_resolution_snapshot(
    record: Path, monkeypatch: pytest.MonkeyPatch, corruption: str,
) -> None:
    from uuid import uuid4
    from agent_worktrees import launch_execution

    monkeypatch.setattr(sessions, "has_mux_session", lambda *_: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda *_: "dead")
    current = tracking.load_record(record)
    current.kind = "session"
    current.status = "finalized"
    current.head_session = "native-original"
    current.sessions = [tracking.SessionEntry("native-original", current.started_at)]
    tracking.save_record(current, record)
    correlation = launch_execution.Correlation(uuid4().hex, uuid4().hex)
    snapshot = (
        record.parent / "launch-attempts" / correlation.attempt_id
        / f"{correlation.resolution_id}.planned-status.json"
    )
    if corruption != "missing":
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(
            "{not-json" if corruption == "invalid_json"
            else '{"version": 2, "status": "finalized"}\n',
            encoding="utf-8",
        )
    with pytest.raises(ValueError, match="refused"):
        native.prepare(
            record, ["copilot", "--acp", "--stdio"], seed_id=None,
            correlation=correlation, admission_only=True,
            native_resume_session="native-original",
        )
