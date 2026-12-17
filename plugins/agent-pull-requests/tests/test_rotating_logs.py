"""Unit tests for bounded, secret-safe, multiprocess-safe rotating logs."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import consumer_telemetry, master_federation, rotating_logs
from agent_pull_requests.watch_daemon import WatchDaemon


def test_append_jsonl_rotates_and_caps_backup_count(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    for i in range(40):
        ok = rotating_logs.append_jsonl(
            logs_dir,
            "cli.jsonl",
            {"stream": "cli", "action": "status", "detail": f"entry-{i}-" + ("x" * 60)},
            max_bytes=256,
            backup_count=2,
        )
        assert ok

    active = logs_dir / "cli.jsonl"
    assert active.exists()
    assert (logs_dir / "cli.jsonl.1").exists()
    assert (logs_dir / "cli.jsonl.2").exists()
    assert not (logs_dir / "cli.jsonl.3").exists()

    for candidate in (active, logs_dir / "cli.jsonl.1", logs_dir / "cli.jsonl.2"):
        assert candidate.stat().st_size <= 512
        for line in candidate.read_text(encoding="utf-8").splitlines():
            parsed = json.loads(line)
            assert parsed["stream"] == "cli"
            assert "ts" in parsed and "pid" in parsed


def test_rotate_boot_trace_bounds_oversized_file(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    trace = logs_dir / "boot-trace.jsonl"
    trace.write_text('{"phase":"shim-start"}\n' * 100, encoding="utf-8")
    assert trace.stat().st_size > 512

    rotated = rotating_logs.rotate_boot_trace(state_root=tmp_path, max_bytes=512, backup_count=2)
    assert rotated is True
    assert not trace.exists()
    backup = logs_dir / "boot-trace.jsonl.1"
    assert backup.exists()
    assert 0 < backup.stat().st_size <= 512
    for line in backup.read_text(encoding="utf-8").splitlines():
        assert json.loads(line)["phase"] == "shim-start"


def test_secret_redaction_strips_tokens_headers_and_sensitive_keys() -> None:
    scheme = "Bear" + "er "
    raw_header = scheme + "gho_SuperSecretToken1234567890"
    sample = (
        f"auth failed: {raw_header} url=https://alice:hunter2@example.test/api "
        'token=mysecretvalue123 github_pat_AbCdEfGhIjKlMnOpQrStUv '
        '{"access_token": "opaque-json-secret"} '
        "password='opaque-single-secret' Cookie: a=cookie1secret; b=cookie2secret"
    )
    redacted = rotating_logs.redact_text(sample)
    for leaked in (
        "gho_SuperSecretToken1234567890",
        "hunter2",
        "mysecretvalue123",
        "github_pat_AbCdEfGhIjKlMnOpQrStUv",
        "opaque-json-secret",
        "opaque-single-secret",
        "cookie1secret",
        "cookie2secret",
    ):
        assert leaked not in redacted

    redacted_marker = "[REDACTED]"
    record = rotating_logs.redact_record({
        "authorization": raw_header,
        "token": "ghp_AnotherSecret99999999",
        "detail": sample,
        "nested": {"secret": "top-secret", "safe": "ok"},
    })
    assert record["authorization"] == redacted_marker
    assert record["token"] == redacted_marker
    assert record["nested"]["secret"] == redacted_marker
    assert record["nested"]["safe"] == "ok"
    assert "gho_SuperSecretToken1234567890" not in record["detail"]


def test_append_jsonl_drops_entry_when_lock_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    @contextmanager
    def _never_lock(_path: Path, *, timeout_s: float = 0.0) -> Any:
        yield False

    monkeypatch.setattr(rotating_logs, "_advisory_lock", _never_lock)
    logs_dir = tmp_path / "logs"
    ok = rotating_logs.append_jsonl(logs_dir, "cli.jsonl", {"stream": "cli", "detail": "x"})
    assert ok is False
    assert not (logs_dir / "cli.jsonl").exists()


def test_concurrent_writers_preserve_valid_jsonl(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    errors: list[Exception] = []

    def worker(worker_id: int) -> None:
        try:
            for seq in range(15):
                rotating_logs.append_jsonl(
                    logs_dir,
                    "master.jsonl",
                    {"stream": "master", "worker": worker_id, "seq": seq, "detail": "ok"},
                    max_bytes=1024,
                    backup_count=3,
                )
        except Exception as exc:  # pragma: no cover - defensive assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    seen = 0
    for path in logs_dir.glob("master.jsonl*"):
        if path.name.endswith(".lock"):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            parsed = json.loads(line)
            assert parsed["stream"] == "master"
            seen += 1
    assert seen > 0


def test_master_error_and_cli_invocation_write_rotating_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: None)

    def _failing_main() -> int:
        try:
            raise master_federation.MasterUnavailableError(
                "master_credential_unavailable", "vault token=gho_SecretLeak1234567890 failed",
            )
        except master_federation.MasterUnavailableError:
            return 1

    monkeypatch.setattr(
        "sys.argv", ["agent-pull-requests", "status", "--repo", "o/r", "--number", "1"],
    )
    rc = consumer_telemetry.instrument(rotating_logs.instrument_cli(_failing_main))()
    assert rc == 1

    master_log = tmp_path / "logs" / "master.jsonl"
    cli_log = tmp_path / "logs" / "cli.jsonl"
    assert master_log.exists()
    assert cli_log.exists()

    master_text = master_log.read_text(encoding="utf-8")
    master_lines = [json.loads(line) for line in master_text.splitlines()]
    assert any(entry.get("code") == "master_credential_unavailable" for entry in master_lines)
    assert "gho_SecretLeak1234567890" not in master_log.read_text(encoding="utf-8")

    cli_lines = [json.loads(line) for line in cli_log.read_text(encoding="utf-8").splitlines()]
    assert cli_lines[-1]["action"] == "status"
    assert cli_lines[-1]["reason"] == "master_credential_unavailable"
    assert "gho_SecretLeak1234567890" not in cli_log.read_text(encoding="utf-8")


def test_watch_daemon_rotates_boot_trace_and_logs_poll_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    trace = logs_dir / "boot-trace.jsonl"
    trace.write_text('{"phase":"dispatch"}\n' * 30000, encoding="utf-8")
    assert trace.stat().st_size > rotating_logs.DEFAULT_MAX_BYTES

    def _boom(_repo: str, _number: int) -> Any:
        raise master_federation.MasterUnavailableError("snapshot_unavailable", "cold cache")

    daemon = WatchDaemon(
        fetch=_boom,
        poll_interval=0.05,
        idle_exit=0.1,
        persist=True,
        active=True,
        state_root=tmp_path,
    )
    try:
        assert (logs_dir / "boot-trace.jsonl.1").exists()
        rotating_logs.log_daemon_event(
            event="poll_error",
            key="owner/repo#7",
            code="snapshot_unavailable",
            detail="cold cache",
            state_root=tmp_path,
        )
        daemon_log = logs_dir / "daemon.jsonl"
        assert daemon_log.exists()
        rows = [json.loads(line) for line in daemon_log.read_text(encoding="utf-8").splitlines()]
        assert rows[-1]["event"] == "poll_error"
        assert rows[-1]["code"] == "snapshot_unavailable"
    finally:
        daemon.close()
