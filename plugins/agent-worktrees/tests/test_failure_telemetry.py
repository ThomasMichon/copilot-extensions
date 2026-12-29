"""Unit and boundary tests for worktrees.lifecycle.v2 and retained failure telemetry."""

from __future__ import annotations

import json
import os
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

    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "reconcile-plugins", "--apply"])
    assert consumer_telemetry.instrument(fail_marketplace)() == 1

    # Successes must NOT consume the retained failure spool.
    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "create"])
    assert consumer_telemetry.instrument(lambda: 0)() == 0

    # Read-only, planning, retired, and unrelated verbs stay unobserved.
    for unobserved in (
        ["update", "--inventory"],
        ["update", "--request-status=req-1"],
        ["update", "--recovery-status"],
        ["update", "--auth-report"],
        ["reconcile-plugins"],
        ["reconcile-plugins", "--peek"],
        ["reconcile-plugins", "--check-update"],
        ["embody", "--dry"],
        ["embody", "--dry-run"],
        ["repair"],
        ["reconcile"],
        ["reconcile-marketplaces"],
    ):
        assert consumer_telemetry.classify(unobserved) is None, unobserved

    retained_rows = _read_jsonl(retained / failure_telemetry.RETAINED_FILENAME)
    assert [(r["stage"], r["outcome"], r["reason"]) for r in retained_rows] == [
        ("worktree_create", "failure", "git_index_lock"),
        ("marketplace_reconcile", "failure", "marketplace_fetch_failed"),
    ]
    assert all(r["source_schema"] == "worktrees.lifecycle.v2" for r in retained_rows)

    # Legacy v1 command receiver gets only v1 stage records (failed create with downgraded reason="other" + successful create).
    if sys.platform.startswith("linux") or sys.platform == "win32":
        v1_rows = _read_jsonl(harness_root / "v1.jsonl")
        assert len(v1_rows) == 2
        assert v1_rows[0]["source_schema"] == "worktrees.lifecycle.v1"
        assert v1_rows[0]["event"]["stage"] == "worktree_create"
        assert v1_rows[0]["event"]["reason"] == "other"
        assert v1_rows[1]["event"]["outcome"] == "success"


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

    def fail_resume() -> int:
        failure_telemetry.note_failure_reason("native_seed_timeout")
        return 1

    monkeypatch.setattr(sys, "argv", ["agent-worktrees", "embody"])
    assert consumer_telemetry.instrument(fail_resume)() == 1
    rows = _read_jsonl(harness_root / "v2.jsonl")
    assert len(rows) == 1
    assert rows[0]["source_schema"] == "worktrees.lifecycle.v2"
    assert rows[0]["event"]["stage"] == "worktree_resume"
    assert rows[0]["event"]["reason"] == "native_seed_timeout"


def test_daemon_failure_emission_respects_cooldown_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install, retained = _setup_retained_bucket(tmp_path, monkeypatch)
    failure_telemetry.clear_daemon_cooldowns()
    clock = [100.0]

    # Without explicit off-sweep initialization, emit_daemon_failure is a zero-I/O no-op.
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, monotonic=lambda: clock[0],
    ) is False
    assert failure_telemetry._daemon_writer is None

    # Initialize off-sweep with valid retained telemetry.json.
    assert failure_telemetry.init_daemon_writer(install / "telemetry.json") is not None
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, monotonic=lambda: clock[0],
    ) is True
    # Within cooldown -> suppressed.
    clock[0] = 120.0
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, monotonic=lambda: clock[0],
    ) is False
    # Past cooldown -> emits again.
    clock[0] = 165.0
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
        cooldown_seconds=60.0, monotonic=lambda: clock[0],
    ) is True
    failure_telemetry.flush_daemon_writer(timeout=5.0)

    rows = _read_jsonl(retained / failure_telemetry.RETAINED_FILENAME)
    assert len(rows) == 2
    assert all(r["stage"] == "roster_publish" and r["reason"] == "project_cleanup_pending" for r in rows)

    # Initializing against missing telemetry.json starts no background writer thread.
    failure_telemetry.clear_daemon_cooldowns()
    assert failure_telemetry.init_daemon_writer(tmp_path / "missing-telemetry.json") is None
    assert failure_telemetry._daemon_writer is None
    assert failure_telemetry.emit_daemon_failure(
        "roster_publish", "project_cleanup_pending",
    ) is False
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

    # AGENT_WORKTREES_CONFIG_DIR must take precedence over -ConfigRoot (runtime root).
    override_cfg = tmp_path / "override-cfg"
    override_cfg.mkdir()
    override_bucket = tmp_path / "override-bucket"
    (override_bucket / "retained").mkdir(parents=True)
    (override_cfg / "telemetry.json").write_text(
        json.dumps({"retained_spool": {"directory": str(override_bucket)}}),
        encoding="utf-8",
    )
    override_env = {**os.environ, "AGENT_WORKTREES_CONFIG_DIR": str(override_cfg)}
    proc2 = subprocess.run(
        [
            shutil.which("pwsh") or "pwsh", "-NoProfile", "-NonInteractive", "-Command",
            f". '{script}'; Write-AwFailureTelemetry -Stage 'worktree_resume' "
            f"-Reason 'native_seed_timeout' -Outcome 'timeout' -ConfigRoot '{install}'",
        ],
        capture_output=True, text=True, timeout=30, check=False, env=override_env,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert len(_read_jsonl(override_bucket / "retained" / "agent-worktrees-shell-telemetry.jsonl")) == 1
    assert len(_read_jsonl(shell_log)) == 1


def test_emit_retained_event_bounds_stalled_filesystem_and_prevents_thread_accumulation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    release = threading.Event()
    calls = [0]

    def _stalled_lookup(_cfg: Path | None = None) -> Path | None:
        calls[0] += 1
        release.wait(timeout=5.0)
        return None

    monkeypatch.setattr(failure_telemetry, "_retained_spool_target", _stalled_lookup)
    event = {"kind": "stage", "stage": "worktree_resume", "outcome": "failure", "reason": "other"}
    started = time.monotonic()
    try:
        assert failure_telemetry.emit_retained_event(event, timeout_seconds=0.1) is False
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        # A second call while the first worker is still stalled drops immediately without spawning another thread.
        assert failure_telemetry.emit_retained_event(event, timeout_seconds=0.1) is False
        assert calls[0] == 1
    finally:
        release.set()
        worker = failure_telemetry._cli_inflight_thread
        if worker is not None:
            worker.join(timeout=2.0)
