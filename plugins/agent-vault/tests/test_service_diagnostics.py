"""Service diagnostics stay bounded, secret-free and available beside stuck credential work."""

from __future__ import annotations

import json
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from agent_vault import cli, extensions, service
from agent_vault.extensions import ExtensionRegistry
from agent_vault.service_diagnostics import (
    MAX_LABELS, OVERFLOW_LABEL, RequestCounters, ServiceDiagnostics, process_memory,
)
from agent_vault.service_status import format_service_status


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> service.VaultService:
    registry = ExtensionRegistry()
    registry._loaded = True
    monkeypatch.setattr(extensions, "_REGISTRY", registry)
    instance = service.VaultService()
    kpdb = str(tmp_path / "fixture.kdbx")
    instance._default_kpdb = kpdb
    instance.cli._cli_path = "synthetic-keepass"
    instance.cli.set_password(kpdb, "fixture-master")
    instance._password_set_at[kpdb] = time.time()
    instance.ttl_override = 0
    return instance


@pytest.fixture
def no_trace() -> Any:
    yield
    tracemalloc.stop()


def test_request_counters_fold_unbounded_action_labels_into_overflow() -> None:
    counters = RequestCounters()
    for index in range(MAX_LABELS + 5):
        counters.record(f"action-{index}", ok=index % 2 == 0, seconds=0.5)
    counters.record("x" * 500, ok=True, seconds=-1.0)
    snapshot = counters.snapshot()
    assert len(snapshot["actions"]) == MAX_LABELS + 1
    assert snapshot["actions"][OVERFLOW_LABEL]["count"] == 6
    assert snapshot["requests"] == MAX_LABELS + 6
    assert all(len(label) <= 48 for label in snapshot["actions"])


@pytest.mark.skipif(sys.platform == "win32", reason="procfs layout")
def test_process_memory_reads_resident_peak_anon_and_threads(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_text(
        "Name:\tpython3\nVmHWM:\t  2048 kB\nVmRSS:\t  1024 kB\nRssAnon:\t   512 kB\nThreads:\t7\n",
        encoding="ascii",
    )
    assert process_memory(status) == {
        "rss_bytes": 1048576, "peak_rss_bytes": 2097152, "anon_bytes": 524288, "native_threads": 7,
    }


def test_trace_snapshot_requires_start_then_reports_growth_against_previous(no_trace: None) -> None:
    diagnostics = ServiceDiagnostics()
    assert diagnostics.handle({"op": "trace-snapshot"})["ok"] is False
    assert diagnostics.handle({"op": "trace-start", "frames": 999})["started"] is True
    assert tracemalloc.get_traceback_limit() == 25
    first = diagnostics.handle({"op": "trace-snapshot", "top": 3})["allocations"]
    retained = [bytearray(4096) for _ in range(64)]
    second = diagnostics.handle({"op": "trace-snapshot", "top": 500})["allocations"]
    assert first["compared_to_previous"] is False and len(first["top"]) <= 3
    assert second["compared_to_previous"] is True
    assert any(
        "tests/test_service_diagnostics.py:" in item["where"]
        and item["size_diff_bytes"] >= 64 * 4096
        for item in second["top"]
    )
    assert diagnostics.handle({"op": "trace-stop"})["stopped"] is True
    assert not tracemalloc.is_tracing() and retained


def test_unknown_op_and_trim_report_without_values() -> None:
    diagnostics = ServiceDiagnostics()
    rejected = diagnostics.handle({"op": "secret-" + "z" * 200})
    assert rejected["ok"] is False and "z" * 49 not in rejected["error"]
    trimmed = diagnostics.handle({"op": "trim", "collect": True})["trim"]
    assert type(trimmed["collected"]) is int
    if sys.platform.startswith("linux"):
        assert trimmed["supported"] is True and type(trimmed["rss_after_bytes"]) is int


def test_service_counts_requests_and_serves_diagnostics_beside_a_held_credential_lock(
    vault: service.VaultService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ping = vault._handle_admitted_request({"action": "ping"})
    assert ping["ok"] is True and ping["memory"]["requests"] == 0

    class HeldLock:
        def __enter__(self) -> None:
            pytest.fail("diagnostics waited on the credential lock")

        def __exit__(self, *_args: object) -> None:
            pytest.fail("diagnostics released the credential lock")

    monkeypatch.setattr(vault, "_credential_lock", HeldLock())
    report = vault._handle_admitted_request({"action": "diagnostics"})
    assert report["ok"] is True
    assert report["requests"]["actions"]["ping"]["count"] == 1
    assert report["requests"]["actions"]["ping"]["failed"] == 0
    assert "fixture-master" not in json.dumps(report)
    assert vault._diagnostics.requests.snapshot()["actions"]["diagnostics"]["count"] == 1


def test_status_line_reports_resident_memory_when_service_provides_it() -> None:
    rendered = format_service_status(
        {"pid": 1, "ttl": 10, "cached": 0, "memory": {"rss_bytes": 300 * 1048576}},
        status="locked", transport="fixture",
    )
    assert ", rss=300 MiB" in rendered
    assert "rss=" not in format_service_status(
        {"pid": 1, "ttl": 10, "cached": 0, "memory": {"rss_bytes": "private"}},
        status="locked", transport="fixture",
    )


def test_cli_queries_existing_service_only_and_explains_old_services(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def send(request: dict[str, Any], timeout: float | None = None, **kwargs: Any) -> dict[str, Any]:
        calls.append((request, kwargs))
        return {"ok": False, "error": "Unknown action: diagnostics"}

    monkeypatch.setattr(cli, "send_command", send)
    assert cli._main(["diagnostics", "--op", "trace-snapshot", "--top", "5"]) == 1
    assert calls == [(
        {"action": "diagnostics", "op": "trace-snapshot", "top": 5},
        {"strict_endpoint": True, "require_endpoint": True},
    )]
    assert "predates diagnostics support" in capsys.readouterr().err
