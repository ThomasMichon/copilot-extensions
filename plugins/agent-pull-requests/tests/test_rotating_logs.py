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
        f"auth failed: Authorization: {raw_header}\n"
        "url=https://alice:hunter2@example.test/api "
        "url2=https://opaque-user-only@example.test/repo "
        "url3=https://opaque-empty-pw:@example.test/repo "
        'token=mysecretvalue123 github_pat_AbCdEfGhIjKlMnOpQrStUv '
        '{"access_token": "opaque-json-secret"} '
        "password='opaque-single-secret' Cookie: a=cookie1secret; b=cookie2secret"
    )
    redacted = rotating_logs.redact_text(sample)
    for leaked in (
        "gho_SuperSecretToken1234567890",
        "hunter2",
        "opaque-user-only",
        "opaque-empty-pw",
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


def test_append_jsonl_drops_oversized_record_and_when_rotation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs_dir = tmp_path / "logs"
    # Single record larger than max_bytes must be dropped instead of exceeding cap.
    assert (
        rotating_logs.append_jsonl(
            logs_dir, "cli.jsonl", {"stream": "cli", "detail": "x" * 200}, max_bytes=64,
        )
        is False
    )
    assert not (logs_dir / "cli.jsonl").exists()

    # If file is full and rotation fails, append must drop rather than breaching max_bytes.
    assert rotating_logs.append_jsonl(
        logs_dir, "cli.jsonl", {"stream": "cli", "detail": "a" * 80}, max_bytes=200,
    )
    monkeypatch.setattr(rotating_logs, "_rotate_locked", lambda *a, **k: False)
    size_before = (logs_dir / "cli.jsonl").stat().st_size
    assert (
        rotating_logs.append_jsonl(
            logs_dir, "cli.jsonl", {"stream": "cli", "detail": "b" * 120}, max_bytes=200,
        )
        is False
    )
    assert (logs_dir / "cli.jsonl").stat().st_size == size_before


def test_master_timeout_and_credential_timeout_classify_and_never_leak_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import urllib.error

    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path))

    # 1. Credential command timeout must not echo secret CLI argv.
    def _timeout_cred(cmd: tuple[str, ...], timeout: float) -> Any:
        raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout)

    cfg = master_federation.MasterConfig(
        url="https://master.example",
        credential_command=(str(tmp_path / "helper"), "--password", "opaqueCredentialValue9764"),
    )
    client = master_federation.MasterClient(cfg, credential_runner=_timeout_cred)

    def _run_auth() -> int:
        try:
            client._authorize()
        except master_federation.MasterUnavailableError as exc:
            assert exc.code == "master_credential_unavailable"
            assert "opaqueCredentialValue9764" not in exc.detail
            return 1
        return 0

    monkeypatch.setattr("sys.argv", ["agent-pull-requests", "status"])
    assert rotating_logs.instrument_cli(_run_auth)() == 1
    assert "opaqueCredentialValue9764" not in (tmp_path / "logs" / "master.jsonl").read_text(
        encoding="utf-8",
    )

    # 2. URLError wrapping TimeoutError must map to master_timeout, not master_unreachable.
    class _TimeoutOpener:
        def open(self, *_a: Any, **_k: Any) -> Any:
            raise urllib.error.URLError(TimeoutError("timed out"))

    client2 = master_federation.MasterClient(
        master_federation.MasterConfig(url="http://127.0.0.1:19999"),
    )
    monkeypatch.setattr(client2, "_opener", lambda *_a: _TimeoutOpener())
    with pytest.raises(master_federation.MasterUnavailableError) as exc_info2:
        client2.health()
    assert exc_info2.value.code == "master_timeout"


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
    import time as _time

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
        idle_exit=0.5,
        persist=True,
        active=True,
        state_root=tmp_path,
    )
    try:
        backup = logs_dir / "boot-trace.jsonl.1"
        assert backup.exists()
        assert backup.stat().st_size <= rotating_logs.DEFAULT_MAX_BYTES
        # Constructing MasterUnavailableError directly must not perform synchronous disk I/O.
        assert not (logs_dir / "master.jsonl").exists()
        reg = daemon.compute(
            "ensure_subscription",
            {
                "repo": "owner/repo",
                "number": 7,
                "scope": "pr",
                "protocol": "github",
                "perspective": "author",
            },
        )
        assert reg.get("ok") is True
        daemon_log = logs_dir / "daemon.jsonl"
        deadline = _time.monotonic() + 3.0
        rows: list[dict[str, Any]] = []
        while _time.monotonic() < deadline:
            if daemon_log.exists():
                lines = [ln for ln in daemon_log.read_text(encoding="utf-8").splitlines() if ln]
                rows = [json.loads(ln) for ln in lines]
                if any(r.get("event") == "poll_error" for r in rows):
                    break
            _time.sleep(0.05)
        poll_rows = [r for r in rows if r.get("event") == "poll_error"]
        assert poll_rows, f"expected async poll_error from registered watch, got {rows}"
        assert poll_rows[-1]["code"] == "snapshot_unavailable"
    finally:
        daemon.close()


def test_terminal_retry_reason_overrides_intermediate_retry_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import consumer_telemetry

    monkeypatch.setenv("AGENT_PULL_REQUESTS_TELEMETRY_SCHEMA", "pull_requests.lifecycle.v2")
    tok = consumer_telemetry._recorded_failure_reason.set(None)
    try:
        consumer_telemetry.note_failure_reason("master_pr_not_found")
        assert consumer_telemetry.current_failure_reason() == "unavailable"
        consumer_telemetry.note_failure_reason("master_identity_mismatch")
        assert consumer_telemetry.current_failure_reason() == "master_identity_mismatch"
        rec = consumer_telemetry.record(
            "status",
            code=1,
            interrupted=False,
            duration_ms=10,
            failure_reason=consumer_telemetry.current_failure_reason(),
        )
        assert rec["reason"] == "master_identity_mismatch"
    finally:
        consumer_telemetry._recorded_failure_reason.reset(tok)


def test_async_daemon_log_sink_close_exits_promptly_when_queue_is_saturated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()

    def _slow_write(**_kwargs: Any) -> bool:
        started.set()
        release.wait(timeout=2.0)
        return True

    monkeypatch.setattr(rotating_logs, "log_daemon_event", _slow_write)
    sink = rotating_logs.AsyncDaemonLogSink(state_root=tmp_path, max_queued=2)
    try:
        assert sink.offer(event="e0") is True
        assert started.wait(timeout=2.0)
        # Fill the bounded queue completely while the worker is blocked in _slow_write.
        assert sink.offer(event="e1") is True
        assert sink.offer(event="e2") is True
        assert sink.offer(event="e3") is False
        release.set()
        sink.close(timeout_s=2.0)
        assert not sink._thread.is_alive()
    finally:
        release.set()
        sink.close(timeout_s=1.0)


def test_instrument_cli_never_persists_unrecognized_argv_as_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    opaque = "z9kQ4mP7vR2xL8nB3cW6yT1jH5fD0sA"
    monkeypatch.setattr("sys.argv", ["agent-pull-requests", opaque])
    rc = rotating_logs.instrument_cli(lambda: 2)()
    assert rc == 2
    cli_log = tmp_path / "logs" / "cli.jsonl"
    raw = cli_log.read_text(encoding="utf-8")
    assert opaque not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert rows[-1]["action"] == "cli"
