"""Service diagnostics stay bounded, secret-free and available beside stuck credential work."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from agent_vault import cli, config, extensions, service, service_diagnostics
from agent_vault.command_transport import CommandRoute
from agent_vault.extensions import ExtensionRegistry
from agent_vault.service_connections import VaultConnections
from agent_vault.service_diagnostics import (
    BUILTIN_ACTIONS, DIAGNOSTICS_VERSION, MAX_LABELS, OVERFLOW_LABEL, UNRECOGNIZED_LABEL,
    RequestCounters, ServiceDiagnostics, process_memory,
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


def test_request_counters_keep_only_known_action_names_and_bound_the_label_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ExtensionRegistry()
    registry._loaded = True
    for index in range(MAX_LABELS):
        registry.register_action(f"ext-action-{index}", lambda *_args: {"ok": True})
    monkeypatch.setattr(extensions, "_REGISTRY", registry)
    counters = RequestCounters()
    leaked = "sk-" + "credential-like-text-" * 4
    counters.record(leaked, ok=False, seconds=0.25)
    counters.record(None, ok=False, seconds=0.0)
    counters.record("get", ok=True, seconds=-1.0)
    for index in range(MAX_LABELS):
        counters.record(f"ext-action-{index}", ok=True, seconds=0.5)
    snapshot = counters.snapshot()
    assert leaked[:8] not in json.dumps(snapshot)
    assert snapshot["actions"][UNRECOGNIZED_LABEL] == {"count": 2, "failed": 2, "seconds": 0.25}
    assert snapshot["actions"]["get"] == {"count": 1, "failed": 0, "seconds": 0.0}
    assert len(snapshot["actions"]) == MAX_LABELS + 1
    assert snapshot["actions"][OVERFLOW_LABEL]["count"] == 2
    assert snapshot["requests"] == MAX_LABELS + 3


def test_builtin_action_labels_cover_the_lock_free_dispatch_set() -> None:
    assert service._DISPATCH_WITHOUT_CREDENTIAL_LOCK <= BUILTIN_ACTIONS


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


class _FakeFunction:
    def __init__(self, call: Any) -> None:
        self.call = call
        self.restype: object = None
        self.argtypes: object = None

    def __call__(self, *args: Any) -> Any:
        return self.call(*args)


def _fake_kernel32(result: int) -> Any:
    def memory_info(handle: int, counters: Any, size: int) -> int:
        assert handle == 77 and size == counters._obj.cb
        counters._obj.WorkingSetSize = 300 * 1048576
        counters._obj.PeakWorkingSetSize = 410 * 1048576
        counters._obj.PrivateUsage = 250 * 1048576
        return result

    class Kernel32:
        GetCurrentProcess = _FakeFunction(lambda: 77)
        K32GetProcessMemoryInfo = _FakeFunction(memory_info)

    return Kernel32()


def test_windows_memory_maps_working_set_peak_and_private_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_diagnostics, "_kernel32", lambda: _fake_kernel32(1))
    assert process_memory(platform="win32") == {
        "rss_bytes": 300 * 1048576, "peak_rss_bytes": 410 * 1048576, "private_bytes": 250 * 1048576,
    }
    monkeypatch.setattr(service_diagnostics, "_kernel32", lambda: _fake_kernel32(0))
    assert process_memory(platform="win32") == {}


@pytest.mark.parametrize("error", [OSError("kernel32 unavailable"), AttributeError("WinDLL")])
def test_windows_memory_is_empty_when_the_native_api_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    def unavailable() -> Any:
        raise error

    monkeypatch.setattr(service_diagnostics, "_kernel32", unavailable)
    assert process_memory(platform="win32") == {}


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
    assert rejected["ok"] is False and "secret-" not in json.dumps(rejected)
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


def _route_sender(route: CommandRoute) -> None:
    route.sender = lambda request, timeout: None


def test_cli_refuses_an_old_service_without_sending_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def send(request: dict[str, Any], timeout: float | None = None, **kwargs: Any) -> dict[str, Any]:
        calls.append(request)
        _route_sender(kwargs["_route"])
        return {"ok": True, "accepting_work": True}

    monkeypatch.setattr(config, "resolve_context", lambda: "fixture-context")
    monkeypatch.setattr(cli, "send_command", send)
    assert cli._main(["diagnostics"]) == 1
    assert calls == [{"action": "ping", "health_only": True}]
    assert "does not advertise diagnostics support" in capsys.readouterr().err


@pytest.mark.parametrize("health", [None, {"ok": False, "error": "timed out"}])
def test_cli_reports_an_unanswered_ping_as_unavailable_not_outdated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], health: Any,
) -> None:
    calls: list[dict[str, Any]] = []

    def send(request: dict[str, Any], timeout: float | None = None, **kwargs: Any) -> Any:
        calls.append(request)
        return health

    monkeypatch.setattr(config, "resolve_context", lambda: "fixture-context")
    monkeypatch.setattr(cli, "send_command", send)
    assert cli._main(["diagnostics"]) == 1
    assert calls == [{"action": "ping", "health_only": True}]
    err = capsys.readouterr().err
    assert "running service unavailable" in err
    assert "does not advertise" not in err


def test_cli_sends_diagnostics_over_the_route_selected_by_a_supporting_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def send(request: dict[str, Any], timeout: float | None = None, **kwargs: Any) -> dict[str, Any]:
        calls.append((request, kwargs))
        if request["action"] == "ping":
            _route_sender(kwargs["_route"])
            return {"ok": True, "diagnostics_versions": [DIAGNOSTICS_VERSION]}
        return {"ok": True, "op": "trace-snapshot", "requests": {"requests": 1}}

    monkeypatch.setattr(config, "resolve_context", lambda: "fixture-context")
    monkeypatch.setattr(cli, "send_command", send)
    assert cli._main(["diagnostics", "--op", "trace-snapshot", "--top", "5"]) == 0
    assert [request for request, _ in calls] == [
        {"action": "ping", "health_only": True},
        {"action": "diagnostics", "op": "trace-snapshot", "top": 5},
    ]
    (_, health_kwargs), (_, report_kwargs) = calls
    assert report_kwargs["_route"] is health_kwargs["_route"]
    assert report_kwargs["_context"] == health_kwargs["_context"] == "fixture-context"
    assert report_kwargs["strict_endpoint"] is report_kwargs["require_endpoint"] is True
    assert json.loads(capsys.readouterr().out)["op"] == "trace-snapshot"


def test_health_advertises_diagnostics_only_with_a_diagnostics_owner(
    vault: service.VaultService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert vault._generation_health()["diagnostics_versions"] == [DIAGNOSTICS_VERSION]
    monkeypatch.setattr(vault, "_diagnostics", None)
    assert vault._generation_health()["diagnostics_versions"] == []


def test_health_ping_and_diagnostics_answer_while_credential_workers_are_saturated() -> None:
    release = threading.Event()
    started = threading.Event()
    threads: dict[str, str] = {}

    class SaturatedService:
        _shutdown = False
        _runtime_can_work = True

        def _handle_admitted_request(
            self, request: dict[str, Any], peer: str, transport: str,
        ) -> dict[str, Any]:
            threads[request["action"]] = threading.current_thread().name
            if request["action"] == "get":
                started.set()
                assert release.wait(5)
            return {"ok": True, "action": request["action"]}

    async def scenario() -> None:
        shared = ThreadPoolExecutor(max_workers=1)
        asyncio.get_running_loop().set_default_executor(shared)
        connections = VaultConnections(cast(Any, SaturatedService()), cast(Any, None))
        writer = cast(asyncio.StreamWriter, object())
        try:
            held = connections.request(writer, {"action": "get"}, "peer", "test")
            queued = connections.request(writer, {"action": "get"}, "peer", "test")
            for _ in range(500):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            ping = connections.request(writer, {"action": "ping", "health_only": True}, "peer", "test")
            report = connections.request(writer, {"action": "diagnostics", "op": "status"}, "peer", "test")
            assert ping is not None and report is not None
            answers = await asyncio.wait_for(asyncio.gather(ping, report), 2)
            assert [answer["action"] for answer in answers] == ["ping", "diagnostics"]
            assert queued is not None and not queued.done()
        finally:
            release.set()
        assert held is not None and queued is not None
        await asyncio.gather(held, queued)
        await connections.close([], [], lambda: None)

    asyncio.run(scenario())
    assert threads["ping"].startswith("vault-control")
    assert threads["diagnostics"].startswith("vault-control")
    assert not threads["get"].startswith("vault-control")
