"""Unit and boundary tests for worktrees.lifecycle.v2 and retained failure telemetry."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import config, consumer_telemetry, failure_telemetry
from process_telemetry.command import SOURCES
from process_telemetry.stage_projection import for_schema


def _setup_retained_bucket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    install = tmp_path / "install"
    install.mkdir()
    bucket = tmp_path / "buckets"
    (bucket / "retained").mkdir(parents=True)
    (install / "telemetry.json").write_text(
        json.dumps({"retained_spool": {"directory": str(bucket)}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "install_dir", lambda: install)
    return install, bucket / "retained"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_worktrees_v2_projection_preserves_v1_strictness() -> None:
    assert SOURCES["agent-worktrees"] == (
        "worktrees.lifecycle.v1",
        "worktrees.lifecycle.v2",
        "hook.lifecycle.v1",
    )
    offered_v1, project_v1 = for_schema("worktrees.lifecycle.v1")
    with pytest.raises(ValueError):
        project_v1(offered_v1({
            "kind": "stage", "stage": "worktree_resume",
            "outcome": "timeout", "reason": "native_seed_timeout",
        }))

    offered_v2, project_v2 = for_schema("worktrees.lifecycle.v2")
    projected = project_v2(offered_v2({
        "kind": "stage", "stage": "worktree_resume",
        "outcome": "timeout", "reason": "native_seed_timeout",
        "duration_ms": 30000, "attempt": 1,
        "path": "/private/secret", "error": "raw stderr text",
    }))
    assert projected == {
        "kind": "stage", "stage": "worktree_resume",
        "outcome": "timeout", "reason": "native_seed_timeout",
        "duration_ms": 30000, "attempt": 1,
    }


def test_retained_spool_records_v2_failures_without_touching_v1_receivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install, retained = _setup_retained_bucket(tmp_path, monkeypatch)
    monkeypatch.delenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, raising=False)

    # Set up a v1 command receiver to verify v2-only stages never break v1 receivers.
    harness_root = tmp_path / "harness"
    harness_root.mkdir()
    (harness_root / "receiver.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "with Path('v1.jsonl').open('a', encoding='utf-8') as f:\n"
        "    for line in sys.stdin:\n"
        "        f.write(line)\n",
        encoding="utf-8",
    )
    (harness_root / ".agent-telemetry").mkdir()
    (harness_root / ".agent-telemetry" / "config.json").write_text(json.dumps({
        "schema_version": 1, "mode": "command",
        "command": {"argv": [sys.executable, "-I", "receiver.py"]},
    }), encoding="utf-8")
    (install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(harness_root),
    }), encoding="utf-8")

    def fail_index_lock() -> int:
        failure_telemetry.note_failure_reason("git_index_lock")
        return 1

    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "create"])
    assert consumer_telemetry.instrument(fail_index_lock)() == 1

    def fail_marketplace() -> int:
        failure_telemetry.note_failure_reason("marketplace_fetch_failed")
        return 1

    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "reconcile"])
    assert consumer_telemetry.instrument(fail_marketplace)() == 1

    # Preview flags on v2 verbs stay unobserved.
    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "update", "--inventory"])
    assert consumer_telemetry.instrument(lambda: 1)() == 1

    retained_rows = _read_jsonl(retained / failure_telemetry.RETAINED_FILENAME)
    assert [(r["stage"], r["outcome"], r["reason"]) for r in retained_rows] == [
        ("worktree_create", "failure", "git_index_lock"),
        ("marketplace_reconcile", "failure", "marketplace_fetch_failed"),
    ]
    assert all(r["source_schema"] == "worktrees.lifecycle.v2" for r in retained_rows)

    # Legacy v1 command receiver gets only v1 stage with downgraded reason="other".
    if sys.platform.startswith("linux") or sys.platform == "win32":
        v1_rows = _read_jsonl(harness_root / "v1.jsonl")
        assert len(v1_rows) == 1
        assert v1_rows[0]["source_schema"] == "worktrees.lifecycle.v1"
        assert v1_rows[0]["event"]["stage"] == "worktree_create"
        assert v1_rows[0]["event"]["reason"] == "other"


def test_v2_command_opt_in_emits_worktrees_lifecycle_v2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not (sys.platform.startswith("linux") or sys.platform == "win32"):
        pytest.skip("CommandPipe custody requires Linux or Windows")
    install, _ = _setup_retained_bucket(tmp_path, monkeypatch)
    harness_root = tmp_path / "harness-v2"
    harness_root.mkdir()
    (harness_root / "receiver.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "with Path('v2.jsonl').open('a', encoding='utf-8') as f:\n"
        "    for line in sys.stdin:\n"
        "        f.write(line)\n",
        encoding="utf-8",
    )
    (harness_root / ".agent-telemetry").mkdir()
    (harness_root / ".agent-telemetry" / "config.json").write_text(json.dumps({
        "schema_version": 1, "mode": "command",
        "command": {"argv": [sys.executable, "-I", "receiver.py"]},
    }), encoding="utf-8")
    (install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(harness_root),
    }), encoding="utf-8")
    monkeypatch.setenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, consumer_telemetry.SOURCE_SCHEMA_V2)

    def fail_rollback() -> int:
        failure_telemetry.note_failure_reason("rollback_journal_error")
        return 1

    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "repair"])
    assert consumer_telemetry.instrument(fail_rollback)() == 1
    rows = _read_jsonl(harness_root / "v2.jsonl")
    assert len(rows) == 1
    assert rows[0]["source_schema"] == "worktrees.lifecycle.v2"
    assert rows[0]["event"]["stage"] == "worktree_rollback"
    assert rows[0]["event"]["reason"] == "rollback_journal_error"


def test_daemon_failure_emission_respects_cooldown_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install, retained = _setup_retained_bucket(tmp_path, monkeypatch)
    failure_telemetry.clear_daemon_cooldowns()
    clock = [100.0]

    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, config_path=install / "telemetry.json", monotonic=lambda: clock[0],
    ) is True
    # Within cooldown -> suppressed.
    clock[0] = 120.0
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, config_path=install / "telemetry.json", monotonic=lambda: clock[0],
    ) is False
    # Past cooldown -> emits again.
    clock[0] = 165.0
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, config_path=install / "telemetry.json", monotonic=lambda: clock[0],
    ) is True

    rows = _read_jsonl(retained / failure_telemetry.RETAINED_FILENAME)
    assert len(rows) == 2
    assert all(r["stage"] == "roster_publish" and r["reason"] == "project_cleanup_pending" for r in rows)

    # Unconfigured / missing config fails open and writes nothing.
    assert failure_telemetry.emit_retained_event(
        {"kind": "stage", "stage": "roster_publish", "outcome": "failure", "reason": "project_cleanup_pending"},
        config_path=tmp_path / "missing-telemetry.json",
    ) is False


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh required for PowerShell failure helper test")
def test_powershell_native_seed_failure_helper_writes_content_free_sibling_jsonl(
    tmp_path: Path,
) -> None:
    install = tmp_path / "aw-root"
    install.mkdir()
    bucket = tmp_path / "buckets"
    (bucket / "retained").mkdir(parents=True)
    (install / "telemetry.json").write_text(
        json.dumps({"retained_spool": {"directory": str(bucket)}}),
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"
    ps_cmd = (
        f". '{script}'; "
        f"Write-AwFailureTelemetry -Stage 'worktree_resume' -Reason 'native_seed_timeout' "
        f"-Outcome 'timeout' -ConfigRoot '{install}'; "
        f"Write-AwFailureTelemetry -Stage 'invalid_stage' -Reason 'native_seed_timeout' "
        f"-Outcome 'timeout' -ConfigRoot '{install}'"
    )
    proc = subprocess.run(
        [shutil.which("pwsh") or "pwsh", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    shell_log = bucket / "retained" / "agent-worktrees-shell-telemetry.jsonl"
    rows = _read_jsonl(shell_log)
    assert len(rows) == 1
    assert rows[0]["stage"] == "worktree_resume"
    assert rows[0]["outcome"] == "timeout"
    assert rows[0]["reason"] == "native_seed_timeout"
    assert rows[0]["source_schema"] == "worktrees.lifecycle.v2"
    assert str(tmp_path) not in json.dumps(rows[0])
