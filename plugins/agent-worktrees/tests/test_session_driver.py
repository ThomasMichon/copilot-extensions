"""The saved driver survives stale record saves and is restored to a new mux."""

from __future__ import annotations

import argparse
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from agent_procutil import no_window_kwargs

from agent_worktrees import (
    agent_policy,
    bridge_acquisition_launch,
    config,
    handoff_cli,
    native_restart_launch as restart,
    native_restart_receipt,
    native_source_context,
    session_driver,
    sessions,
    tracking,
)


def test_driver_stamps_survive_stale_full_record_saves(
    sample_record: tracking.WorktreeRecord, tmp_path: Path,
) -> None:
    path = tmp_path / "worktree.yaml"
    tracking.save_record(sample_record, path)
    legacy = path.read_bytes()
    stale = tracking.load_record(path)
    assert stale.driven_by is None and stale.driven_by_revision == 0
    tracking.save_record(stale, path)
    assert path.read_bytes() == legacy
    assert "driven_by" not in yaml.safe_load(legacy)
    assert "driven_by_revision" not in yaml.safe_load(legacy)

    label = "agent: west"
    assert session_driver.stamp_driven_by(sample_record.worktree_id, label, path=path)
    stale.summary = "unrelated write before set"
    tracking.save_record(stale, path, preserve_handoff_reservations=False)
    before_clear = tracking.load_record(path)
    assert before_clear.driven_by == yaml.safe_load(path.read_bytes())["driven_by"] == label
    assert before_clear.summary == stale.summary

    assert session_driver.stamp_driven_by(sample_record.worktree_id, None, path=path)
    before_clear.summary = "unrelated write before clear"
    tracking.save_record(before_clear, path)
    cleared = tracking.load_record(path)
    assert cleared.driven_by is None and cleared.driven_by_revision > 0
    assert "driven_by" not in yaml.safe_load(path.read_bytes())
    assert yaml.safe_load(path.read_bytes())["driven_by_revision"] == cleared.driven_by_revision


def test_explicit_clear_on_legacy_record_records_cleared_revision(
    sample_record: tracking.WorktreeRecord, tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.yaml"
    tracking.save_record(sample_record, path)
    assert session_driver.stamp_driven_by(sample_record.worktree_id, None, path=path)
    rec = tracking.load_record(path)
    assert rec.driven_by is None and rec.driven_by_revision == 1
    env = {"AGENT_BRIDGE_DRIVEN_BY": "repo-default"}
    assert session_driver.apply_saved(env, rec) is None
    assert env["AGENT_BRIDGE_DRIVEN_BY"] == ""
    assert session_driver.stamp_driven_by(sample_record.worktree_id, None, path=path)
    assert tracking.load_record(path).driven_by_revision == 1


def test_driver_stamp_does_not_create_missing_record(tmp_path: Path) -> None:
    path = tmp_path / "missing.yaml"
    assert not session_driver.stamp_driven_by("missing", "driver", path=path)
    assert not path.exists()
    with pytest.raises(session_driver.DriverPersistenceError, match="record not found"):
        session_driver.stamp_driven_by("missing", "driver", path=path, require_record=True)


def test_driver_stamp_raises_on_lock_or_write_failure(
    monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord, tmp_path: Path,
) -> None:
    path = tmp_path / "worktree.yaml"
    tracking.save_record(sample_record, path)

    def fail_lock(*args: object, **kwargs: object) -> object:
        raise TimeoutError("record lock timed out")

    monkeypatch.setattr(tracking, "_RecordLock", fail_lock)
    with pytest.raises(session_driver.DriverPersistenceError, match="record lock timed out"):
        session_driver.stamp_driven_by(sample_record.worktree_id, None, path=path)


@pytest.mark.parametrize(("mux", "target"), [("tmux", "=wt-test"), ("psmux", "wt-test")])
def test_mux_session_env_var_uses_exact_native_target(
    monkeypatch: pytest.MonkeyPatch, mux: str, target: str,
) -> None:
    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv == [mux, "show-environment", "-t", target, "KEY"]
        assert kwargs == {"capture_output": True, "text": True, "timeout": 2.0, **no_window_kwargs()}
        return subprocess.CompletedProcess(argv, 0, "warning: ignored\nKEY= test=value \nOTHER=2\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert sessions.mux_session_env_var("test", "KEY", mux=mux) == "test=value"


@pytest.mark.parametrize(("status", "stdout"), [(0, "-KEY\n"), (0, "KEY= \n"), (1, "KEY=value\n")])
def test_mux_session_env_var_returns_none_for_absence_or_failure(
    monkeypatch: pytest.MonkeyPatch, status: int, stdout: str,
) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, status, stdout),
    )
    assert sessions.mux_session_env_var("test", "KEY") is None


@pytest.mark.parametrize("error", [OSError("missing mux"), subprocess.TimeoutExpired("mux", 2.0)])
def test_mux_session_env_var_is_best_effort(
    monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise error

    monkeypatch.setattr(subprocess, "run", run)
    assert sessions.mux_session_env_var("test", "KEY") is None


@pytest.mark.parametrize(
    ("stamp", "expected_env"),
    [
        ("recovery-driver", "recovery-driver"),
        (None, ""),
        ("unset", "repo-default"),
    ],
)
def test_native_restart_reads_driver_under_record_lock(
    monkeypatch: pytest.MonkeyPatch, sample_record: tracking.WorktreeRecord,
    tmp_path: Path, capfd: pytest.CaptureFixture[str],
    stamp: str | None, expected_env: str,
) -> None:
    worktree_id = sample_record.worktree_id
    path = tmp_path / f"{worktree_id}.yaml"
    tracking.save_record(sample_record, path)
    target_epoch = {"platform": "linux", "environment_id": "env", "boot_id": "boot"}
    repo = SimpleNamespace(launch={}, setup_hook={}, env_script={}, copilot_path={}, anchor=tmp_path)
    request = {"request_id": "request", "expected": {
        "worktree_id": worktree_id, "worktree_path": sample_record.worktree_path,
        "native_session_id": "conversation", "target_epoch": target_epoch,
    }}
    monkeypatch.setattr(restart, "_request", lambda _: request)
    monkeypatch.setattr(native_source_context, "epoch", lambda: target_epoch)
    monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "load_config", lambda: SimpleNamespace(default_repo=repo))
    monkeypatch.setattr(agent_policy, "require", lambda _: None)
    monkeypatch.setattr(handoff_cli, "_repo_for_record", lambda *_: repo)
    monkeypatch.setattr(restart, "_refusal", lambda *_: None)
    monkeypatch.setattr(bridge_acquisition_launch, "launch_fence", lambda *_: nullcontext())
    monkeypatch.setattr(native_restart_receipt, "find", lambda *_: None)
    monkeypatch.setattr(native_restart_receipt, "read", lambda _: None)
    monkeypatch.setattr(native_restart_receipt, "write", lambda *_, **kwargs: None)
    monkeypatch.setattr(handoff_cli, "_build_launch_cmd", lambda *_, **kwargs: ["copilot"])
    monkeypatch.setattr(handoff_cli, "_repo_session_env", lambda *_: {"AGENT_BRIDGE_DRIVEN_BY": "repo-default"})
    monkeypatch.setattr(handoff_cli, "_build_env", lambda _p, session_env, **kwargs: dict(session_env))

    def preflight(*_: object) -> SimpleNamespace:
        if stamp != "unset":
            assert session_driver.stamp_driven_by(worktree_id, stamp, path=path)
        return SimpleNamespace(error=None)

    def launch(
        _worktree_id: str, _cwd: str, _command: list[str], env: dict[str, str],
    ) -> dict[str, bool]:
        assert env["AGENT_BRIDGE_DRIVEN_BY"] == expected_env
        return {"ok": True, "created": True}

    monkeypatch.setattr(handoff_cli, "_preflight_launch", preflight)
    monkeypatch.setattr(sessions, "mux_new_session", launch)
    assert restart.cmd_embody(argparse.Namespace()) == 0
    assert '"state": "mux-created"' in capfd.readouterr().out
